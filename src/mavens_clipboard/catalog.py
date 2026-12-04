"""Built-in snippet catalogs: emoji, kaomoji, symbols.

Small and dependency-free; each category maps a label to a list of
(text, name) pairs for one-click insertion.
"""

EMOJI: dict[str, list[tuple[str, str]]] = {
    "Smileys": [
        ("😀", "grinning"), ("😄", "grinning squint eyes"), ("😃", "grinning open"),
        ("😁", "beaming"), ("😆", "laughing"), ("😅", "sweat smile"),
        ("😂", "joy"), ("🙂", "slight smile"), ("😉", "wink"), ("😍", "heart eyes"),
        ("🤩", "star eyes"), ("😘", "kiss"), ("😜", "wink tongue"),
        ("🤔", "thinking"), ("🤨", "squint"), ("😐", "neutral"), ("😴", "sleeping"),
        ("😭", "crying"), ("😤", "triumph"), ("😡", "pouting"), ("🙃", "upside down"),
        ("🤯", "exploding head"), ("🫡", "saluting"), ("🥳", "partying"),
    ],
    "Gestures": [
        ("👍", "thumbs up"), ("👎", "thumbs down"), ("👏", "clap"), ("🙌", "raised hands"),
        ("🙏", "praying hands"), ("💪", "flexed biceps"), ("👌", "ok hand"),
        ("✌️", "victory"), ("🤞", "crossed fingers"), ("🤟", "love you sign"),
        ("👀", "eyes"), ("👋", "waving"),
    ],
    "Objects & hearts": [
        ("❤️", "red heart"), ("💔", "broken heart"), ("✨", "sparkles"),
        ("🔥", "fire"), ("⚡", "high voltage"), ("🚀", "rocket"), ("🎉", "party popper"),
        ("🎯", "dart"), ("💯", "hundred"), ("💡", "bulb"), ("📌", "pushpin"),
        ("✅", "check box"), ("❌", "cross mark"), ("📎", "paperclip"),
    ],
}

KAOMOJI: dict[str, list[tuple[str, str]]] = {
    "Faces": [
        ("¯\\_(ツ)_/¯", "shrug"), ("( ͡° ͜ʖ ͡°)", "side eye"), ("ᕕ( ᐛ )ᕗ", "rage"),
        ("ʘ‿ʘ", "blank"), ("(⌐■_■)", "determined"), ("ಠ_ಠ", "unimpressed"),
        ("¯\\_(ツ)_/¯", "shrug plain"), ("(≧∇≦)", "happy closed"), ("(¬_¬)", "meh"),
        ("(>_<)", "flustered"), ("T_T", "crying"), ("(ಥ_ಥ)", "sad"),
    ],
    "Actions": [
        ("→", "right arrow"), ("←", "left arrow"), ("↔", "left right"),
        ("↕", "up down"), ("⇐", "thick left"), ("⇒", "thick right"),
    ],
}

SYMBOLS: dict[str, list[tuple[str, str]]] = {
    "Arrows": [
        ("←", "left"), ("→", "right"), ("↑", "up"), ("↓", "down"),
        ("↔", "horizontal"), ("↕", "vertical"), ("⇐", "thick left"),
        ("⇒", "thick right"), ("⟵", "long left"), ("⟶", "long right"),
    ],
    "Math": [
        ("×", "multiplication"), ("÷", "division"), ("≈", "approximately"),
        ("≠", "not equal"), ("≤", "less or equal"), ("≥", "greater or equal"),
        ("∞", "infinity"), ("∑", "sigma"), ("√", "square root"), ("π", "pi"),
    ],
    "Currency & misc": [
        ("$", "dollar"), ("€", "euro"), ("£", "pound"), ("₹", "rupee"),
        ("©", "copyright"), ("®", "registered"), ("™", "trademark"),
        ("…", "ellipsis"), ("§", "section"), ("¶", "pilcrow"), ("Ω", "omega"),
    ],
}
