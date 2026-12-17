"""Hebrew display names for LYN staff.

Profiles created from the Supabase dashboard get their e-mail prefix as the
name (e.g. "goldi"), so the portal shows them in Hebrew here. A name that is
already written in Hebrew is shown as is; it can be edited in ניהול מערכת > משתמשים.
"""
import re

HEBREW_NAMES = {
    'goldi': 'גולדי', 'goldie': 'גולדי', 'goldy': 'גולדי',
    'bruchi': 'ברוכי', 'bruchy': 'ברוכי', 'bruhi': 'ברוכי', 'bruchie': 'ברוכי', 'brochi': 'ברוכי', 'baruchi': 'ברוכי',
    'hodaya': 'הודיה', 'hodaia': 'הודיה', 'hodiya': 'הודיה',
    'noa': 'נועה', 'noaa': 'נועה', 'noah': 'נועה',
    'osnat': 'אסנת', 'asnat': 'אסנת', 'osnath': 'אסנת',
    'niv': 'ניב', 'nivsade': 'ניב', 'nivs': 'ניב',
}


def display_name(full_name: str | None, email: str | None = None) -> str:
    name = (full_name or '').strip()
    if re.search(r'[\u0590-\u05FF]', name):
        return name
    for source in (name, (email or '').split('@')[0]):
        for token in re.split(r'[^a-zA-Z]+', source.lower()):
            if token in HEBREW_NAMES:
                return HEBREW_NAMES[token]
    return name or (email or '')
