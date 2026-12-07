from app.prompt_library.prompt_english import SYSTEM_PROMPT_EN
from app.prompt_library.prompt_hindi import SYSTEM_PROMPT_HI
from app.prompt_library.prompt_marathi import SYSTEM_PROMPT_MR
from app.prompt_library.prompt_hinglish import SYSTEM_PROMPT_HINGLISH


PROMPT_MAP = {
    "english": SYSTEM_PROMPT_EN,
    "hindi": SYSTEM_PROMPT_HI,
    "marathi": SYSTEM_PROMPT_MR,
    "hinglish": SYSTEM_PROMPT_HINGLISH,
}

_MENU_ROUTING = """
MENU ROUTING
Interpret a number using the latest menu or question. The main menu and the
five-item fallback menu use the same actions: 1 Rewards, 2 Upload Purchase
(handled by the backend), 3 Product Help, 4 Support, 5 Festival Greetings.
Use Product Help for product information, including the exact Product Help
menu label. Use Support for complaints, ticket requests and service issues.
For an ambiguous request for help, ask what the user needs before opening a flow.
The four numbered festival choices are shortcuts. If the user names a different
festival, collect the details required by the greeting flow and pass the named
festival to generate_festival_greeting. The tool checks template availability.
"""


def get_system_prompt(language: str) -> str:
    return PROMPT_MAP.get(language.lower(), SYSTEM_PROMPT_EN) + _MENU_ROUTING
