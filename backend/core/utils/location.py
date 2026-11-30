"""Cleaning for the state / city a person gives about where they are from."""

STATE_MAX = 60
CITY_MAX = 80


def _clean(value, label, max_len):
    if value is None:
        return "", None
    if not isinstance(value, str):
        return "", f"{label} must be text"
    text = " ".join(value.split())
    if len(text) > max_len:
        return "", f"{label} must be {max_len} characters or fewer"
    return text, None


def clean_location(state, city):
    """
    Returns (state, city, error). Whitespace is trimmed and collapsed, both are
    optional, but a city on its own is refused: a city only means something
    next to its state, and the reports that count people by state would
    otherwise miss them.
    """
    state, error = _clean(state, "State", STATE_MAX)
    if error:
        return "", "", error
    city, error = _clean(city, "City", CITY_MAX)
    if error:
        return "", "", error
    if city and not state:
        return "", "", "Choose a state before adding a city"
    return state, city, None
