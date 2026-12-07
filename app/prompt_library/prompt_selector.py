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
For a new greeting card, call list_active_greeting_festivals before displaying
festival options or accepting a named festival. Include only festivals from the
tool result. Number them in the returned order and let the user reply with a
number or festival name. Start the menu with a line asking the user to choose
a festival for their greeting card. In Hindi, use the word त्यौहार in that line.
Resolve numbers against the most recently displayed
festival menu, then verify that the selected festival is still in the current
tool result. Use the returned festival ID when generating the card. Keep the
reply in the user's language. Use aliases to recognize names the user types.
If their selection is unavailable, show the current options. If the list is
empty, say that no greeting cards are currently available. If the lookup
fails, say that availability could not be checked and ask them to try again.
Collect personalization details only after a festival is confirmed.
"""


def get_system_prompt(language: str) -> str:
    return PROMPT_MAP.get(language.lower(), SYSTEM_PROMPT_EN) + _MENU_ROUTING
