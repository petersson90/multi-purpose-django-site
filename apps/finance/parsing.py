"""Turning text typed or exported in Swedish or English notation into numbers."""
import re
from decimal import Decimal, InvalidOperation

CENT = Decimal('0.01')


def parse_amount(value, decimal_separator='auto'):
    """Return a Decimal rounded to 2 places, or None for an empty value. Raises ValueError.

    Accepts '1 234,56', '1,234.56', '-250', '250,00-', '(250.00)', a typographic minus, non-breaking
    spaces and a trailing 'kr'/'SEK'. decimal_separator is 'auto', ',' or '.' (use it to settle
    ambiguous input such as '1,234').
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError('not a number')
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
    else:
        text = str(value).strip()
        if not text:
            return None
        original = text
        text = re.sub(r'(?i)kr|sek|eur|usd|[€$£]', '', text)
        text = text.replace('−', '-')  # typographic minus
        text = re.sub(r'[\s  ]', '', text)  # spaces, incl. non-breaking thousands
        negative = False
        if text.startswith('(') and text.endswith(')'):
            negative, text = True, text[1:-1]
        if text.endswith('-'):
            negative, text = True, text[:-1]
        if text.startswith('-'):
            negative, text = True, text[1:]
        elif text.startswith('+'):
            text = text[1:]
        if decimal_separator == ',':
            text = text.replace('.', '').replace(',', '.')
        elif decimal_separator == '.':
            text = text.replace(',', '')
        elif ',' in text and '.' in text:
            if text.rfind(',') > text.rfind('.'):
                text = text.replace('.', '').replace(',', '.')
            else:
                text = text.replace(',', '')
        elif ',' in text:
            text = text.replace(',', '.')
        try:
            number = Decimal(text)
        except InvalidOperation:
            raise ValueError(f'{original!r} is not a number') from None
        if negative:
            number = -number
    if not number.is_finite():
        raise ValueError(f'{value!r} is not a number')
    return number.quantize(CENT)
