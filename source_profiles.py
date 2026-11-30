"""Brand capabilities and safe notification defaults, independent of scrapers."""
PROFILES = {
    'hmt.in': {'brand': 'HMT', 'label': 'HMT Watches', 'rules': True},
    'hmt.store': {'brand': 'HMT', 'label': 'HMT Watches Store', 'rules': True},
    'dwc': {'brand': 'DWC', 'label': 'Delhi Watch Company', 'rules': False},
}
DWC_EVENTS = ('new', 'back_in_stock', 'out_of_stock')
CHANNELS = ('telegram', 'whatsapp')


def supports_rules(source):
    return bool(PROFILES.get(source, {}).get('rules'))


def defaults(source):
    return {'telegram': source in PROFILES, 'whatsapp': supports_rules(source)}


def routing(settings):
    """Only literal booleans are accepted; malformed stored overrides fail closed."""
    if not isinstance(settings, dict):
        return {s: dict.fromkeys(CHANNELS, False) for s in PROFILES}
    return {s: {c: (not (s == "dwc" and c == "whatsapp") and settings.get(s, defaults(s)).get(c, False) is True
                    if isinstance(settings.get(s, defaults(s)), dict) else False)
                for c in CHANNELS} for s in PROFILES}
