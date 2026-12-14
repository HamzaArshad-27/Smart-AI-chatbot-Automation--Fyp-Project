"""Conversations about what to buy. Product facts come from the catalog."""
import re


GUIDED_REQUEST = re.compile(
    r"\b(?:help me (?:choose|pick|find|decide)|what (?:should|would) i (?:buy|get)|"
    r"what (?:\w+ ){0,3}should i get|recommend(?: me)? (?:a|an|some|something)|"
    r"not sure (?:what|which)|something for|(?:a |an )?gift (?:for|idea))\b", re.I,
)
NEW_TOPIC = re.compile(r'\b(?:new search|start over|forget (?:that|those)|instead show)\b', re.I)
SKIP_PURPOSE = re.compile(r'(?:anything|general use|no preference|not sure|show me some options)[.!]?', re.I)
SKIP_BUDGET = re.compile(r'(?:any price|no (?:set )?budget|no price limit|no preference|not sure)[.!]?', re.I)
REQUIRED_FEATURE = re.compile(
    r'\b(?:must have|needs? to have|has to have|with)\s+(?:an?\s+)?([\w-]+(?:\s+[\w-]+){0,4})', re.I,
)

QUESTIONS = {
    'product': ('What kind of product are you looking for?', []),
    'use_case': ('What will you mainly use it for?', ['Everyday use', 'No preference']),
    'budget': ('What’s the most you’d like to spend?', ['No set budget']),
}


def guided_product(message):
    """Recognize a direct product noun inside common recommendation requests."""
    patterns = (
        r"\bwhat (.{2,50}?) should i get\b",
        r"\b(?:help me (?:choose|pick|find)|recommend(?: me)?)\s+(?:an?|some|the)\s+(.+)",
        r"\bi (?:need|want|am looking for)\s+(?:an?|the)\s+(.+)",
    )
    for pattern in patterns:
        match = re.search(pattern, message, re.I)
        if match:
            item = re.split(r'\s+(?:for|and|with|under|below|between)\b|[.!?;,]', match[1], maxsplit=1, flags=re.I)[0].strip()
            if item.casefold() not in {'gift', 'product', 'item', 'something', 'recommendation'} and 1 <= len(item.split()) <= 5:
                return item[:100]
    return None


def stated_purpose(message):
    match = re.search(r'\bfor\s+([\w-][^.!?;,]{0,119})', message, re.I)
    if match:
        purpose = re.split(r'\s+(?:under|below|with|between|and my budget)\b', match[1], maxsplit=1, flags=re.I)[0].strip()
        return purpose[:120] or None
    return None


def clarify_shopper(constraints, guidance, requested=None):
    """Return at most one unresolved decision."""
    has_product = bool(constraints.get('query') or constraints.get('category'))
    if not has_product:
        return 'product'
    if requested == 'use_case' or (not requested and not guidance.get('use_case')):
        if not guidance.get('use_case') and 'use_case' not in guidance.get('answered', ()):
            return 'use_case'
    if not any(constraints.get(key) is not None for key in ('min_usd', 'max_usd')) and 'budget' not in guidance.get('answered', ()):
        return 'budget'
    return None


def question_reply(field):
    text, options = QUESTIONS[field]
    return {'response': text, 'suggestions': [], 'quick_replies': options, 'pending_question': field}
