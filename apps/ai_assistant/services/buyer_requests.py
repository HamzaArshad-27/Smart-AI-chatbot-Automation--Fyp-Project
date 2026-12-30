"""Recognize literal catalog requests that should take precedence over model guesses."""
import re


APPRECIATION = re.compile(
    r"""(?:i\s+said[\s,:]+)?["“']?(?:
        (?:very|so|really)\s+(?:nice|nyc|good|cool|helpful)
        | nice(?:\s+(?:one|work|job))? | great(?:\s+(?:work|job))?
        | awesome | amazing | perfect | cool | well\s+done
        | (?:that(?:['’]s|\s+is)\s+|looks?\s+|sounds?\s+)(?:nice|good|great|awesome|perfect)
        | (?:i\s+)?(?:like|love)\s+(?:it|that|this)
        | you(?:['’]re|\s+are)\s+(?:great|awesome|amazing|helpful|the\s+best)
    )["”']?(?:[\s,.!…]*?(?:thanks|thank\s+you))?[\s.!…😊🙂👍❤️🤩🙌]*""",
    re.I | re.X,
)


CATALOG_LIST = re.compile(
    r"(?:can (?:you|i) |could you |please )?"
    r"(?:show me|give me|list|browse|what are|see)\s+(?:(?:the|your|all)\s+)*"
    r"(?:list|categor(?:y|ies)(?: list)?|list of (?:product |shop )?categories)(?: please)?",
    re.I,
)
STOCK_PREFIX = re.compile(
    r"^(?:is there (?:any )?|are there (?:any )?|is |are |do you (?:currently )?have (?:any )?|"
    r"what(?:'s| is) (?:the )?(?:current )?(?:stock|availability) (?:of|for) )", re.I,
)
STOCK_SUFFIX = re.compile(r'\s+(?:currently\s+)?(?:available|in[ -]stock|out of stock)(?:\s+right now)?$', re.I)
MODEL_NUMBER = re.compile(r'\bmodel\s+#?[\w-]*\d[\w-]*\b', re.I)
MODEL_QUESTION = re.compile(r"(?:what(?:'s| is)|which is|tell me) (?:the )?(?:([\w -]{1,60}) )?models?", re.I)
FRUSTRATION = re.compile(r"\b(?:are you (?:dumb|stupid)|you (?:got|keep getting) (?:it|that) wrong)\b", re.I)
COLOR = r'(?:black|white|blue|navy|red|green|brown|tan|grey|gray|beige|pink|purple|yellow|orange|silver|gold|cream|burgundy)'
COLOR_SUFFIX = re.compile(rf'(?:^|\s+)in (?P<color>{COLOR})(?: colou?r)?$', re.I)
COLOR_PREFIX = re.compile(rf'^(?P<color>{COLOR})\s+(?P<item>[\w -]+)$', re.I)


def stock_request(message):
    text = message.strip(' .!?')
    prefix = STOCK_PREFIX.match(text)
    suffix = STOCK_SUFFIX.search(text)
    if not prefix or not (suffix or prefix[0].lower().startswith(('do you', 'what'))):
        return None
    name = text[prefix.end():suffix.start() if suffix else len(text)].strip(' "\u201c\u201d')
    if not name or len(name) > 200 or name.lower() in ('it', 'that one', 'this one', 'the first one', 'the second one'):
        return None
    return name


def color_request(message, lookup):
    text = lookup.sub('', message.strip(' .!?')).strip()
    text = re.sub(r'^(?:(?:is|are) there )?(?:any|some|a|an)\s+', '', text, flags=re.I)
    if suffix := COLOR_SUFFIX.search(text):
        item = re.sub(r'\s+(?:available|in stock)$', '', text[:suffix.start()], flags=re.I)
        return item.strip(), suffix['color'].lower()
    if match := COLOR_PREFIX.fullmatch(text):
        return match['item'].strip(), match['color'].lower()
    return None
