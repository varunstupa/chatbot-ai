"""Greetings and thanks ("Hii", "thanks", "ok bye") get a friendly reply without the guides.

Only a message made of nothing but such words matches: "Hi, how do I add players?" is a question
and goes to the guides as usual. The reply is in the language of the greeting word; no model
call is made and the message does not count against the user's question limit.
"""

from __future__ import annotations

import re
import unicodedata

# Greeting words -> reply language. Hindi in English letters is "hi-latn" (same code as language.py).
_GREETINGS: dict[str, str] = {
    "hi": "en", "hii": "en", "hiii": "en", "hello": "en", "helo": "en", "hello there": "en",
    "hey": "en", "heya": "en", "hiya": "en", "hi there": "en", "hey there": "en", "greetings": "en",
    "good morning": "en", "good afternoon": "en", "good evening": "en", "good day": "en",
    "namaste": "hi-latn", "namaskar": "hi-latn", "namaskaar": "hi-latn", "pranam": "hi-latn",
    "नमस्ते": "hi", "नमस्कार": "hi", "प्रणाम": "hi",
    "hallo": "de", "guten tag": "de", "guten morgen": "de", "moin": "de", "servus": "de",
    "bonjour": "fr", "salut": "fr", "bonsoir": "fr",
    "hola": "es", "buenos días": "es", "buenos dias": "es", "buenas tardes": "es", "buenas": "es",
    "ciao": "it", "buongiorno": "it", "buonasera": "it", "salve": "it",
    "olá": "pt", "ola": "pt", "oi": "pt", "bom dia": "pt", "boa tarde": "pt",
    "hoi": "nl", "goedemorgen": "nl", "goedendag": "nl", "dag": "nl",
    "hej": "sv", "hei": "no", "goddag": "da",
    "cześć": "pl", "czesc": "pl", "dzień dobry": "pl", "dzien dobry": "pl",
    "ahoj": "cs", "dobrý den": "cs", "dobry den": "cs",
}
# Thanks, okay and goodbye words -> reply language.
_CLOSINGS: dict[str, str] = {
    "thanks": "en", "thank you": "en", "thankyou": "en", "thx": "en", "ty": "en", "tysm": "en",
    "thanks a lot": "en", "thank you so much": "en", "thanks so much": "en", "many thanks": "en",
    "ok": "en", "okay": "en", "okk": "en", "k": "en", "got it": "en", "great": "en", "cool": "en",
    "nice": "en", "perfect": "en", "awesome": "en", "done": "en", "fine": "en", "alright": "en",
    "bye": "en", "goodbye": "en", "good bye": "en", "see you": "en", "cya": "en",
    "dhanyavad": "hi-latn", "dhanyawad": "hi-latn", "shukriya": "hi-latn", "theek hai": "hi-latn",
    "thik hai": "hi-latn", "accha": "hi-latn", "acha": "hi-latn",
    "धन्यवाद": "hi", "शुक्रिया": "hi", "ठीक है": "hi",
    "danke": "de", "danke schön": "de", "vielen dank": "de", "tschüss": "de", "tschuss": "de",
    "merci": "fr", "merci beaucoup": "fr", "au revoir": "fr",
    "gracias": "es", "muchas gracias": "es", "adiós": "es", "adios": "es",
    "grazie": "it", "grazie mille": "it", "arrivederci": "it",
    "obrigado": "pt", "obrigada": "pt", "tchau": "pt",
    "bedankt": "nl", "dank je": "nl", "dank u": "nl", "doei": "nl",
    "tack": "sv", "tak": "da", "takk": "no",
    "dziękuję": "pl", "dziekuje": "pl", "děkuji": "cs", "dekuji": "cs",
}
# Words that may follow a greeting or thanks without making it a question.
_FILLERS = {"there", "all", "everyone", "bot", "assistant", "team", "sir", "madam", "mam", "ji",
            "buddy", "friend", "again", "very", "much", "so", "a", "lot", "you", "and"}

_GREETING_REPLY = {
    "en": "Hi! I'm your event assistant. Ask me how to do something in the app, for example how to create a tournament or add categories.",
    "hi-latn": "Namaste! Main aapka event assistant hoon. App mein koi bhi kaam kaise karein, mujhse poochiye, jaise tournament kaise banayein ya categories kaise add karein.",
    "hi": "नमस्ते! मैं आपका इवेंट असिस्टेंट हूँ। ऐप में कोई भी काम कैसे करें, मुझसे पूछिए, जैसे टूर्नामेंट कैसे बनाएँ या कैटेगरी कैसे जोड़ें।",
    "de": "Hallo! Ich bin dein Event-Assistent. Frag mich, wie du etwas in der App erledigst, zum Beispiel ein Turnier erstellen oder Kategorien hinzufügen.",
    "fr": "Bonjour ! Je suis votre assistant d'événements. Demandez-moi comment faire quelque chose dans l'application, par exemple créer un tournoi ou ajouter des catégories.",
    "es": "¡Hola! Soy tu asistente de eventos. Pregúntame cómo hacer algo en la aplicación, por ejemplo crear un torneo o añadir categorías.",
    "it": "Ciao! Sono il tuo assistente per gli eventi. Chiedimi come fare qualcosa nell'app, ad esempio creare un torneo o aggiungere categorie.",
    "pt": "Olá! Sou o seu assistente de eventos. Pergunte-me como fazer algo no aplicativo, por exemplo criar um torneio ou adicionar categorias.",
    "nl": "Hallo! Ik ben je evenementassistent. Vraag me hoe je iets doet in de app, bijvoorbeeld een toernooi aanmaken of categorieën toevoegen.",
    "sv": "Hej! Jag är din evenemangsassistent. Fråga mig hur du gör något i appen, till exempel skapar en turnering eller lägger till kategorier.",
    "da": "Hej! Jeg er din eventassistent. Spørg mig, hvordan du gør noget i appen, for eksempel opretter en turnering eller tilføjer kategorier.",
    "no": "Hei! Jeg er arrangementsassistenten din. Spør meg hvordan du gjør noe i appen, for eksempel oppretter en turnering eller legger til kategorier.",
    "pl": "Cześć! Jestem Twoim asystentem wydarzeń. Zapytaj mnie, jak zrobić coś w aplikacji, na przykład utworzyć turniej lub dodać kategorie.",
    "cs": "Dobrý den! Jsem váš asistent pro akce. Zeptejte se mě, jak něco v aplikaci udělat, například vytvořit turnaj nebo přidat kategorie.",
}
_CLOSING_REPLY = {
    "en": "Glad I could help! Ask me anytime if you need anything else.",
    "hi-latn": "Khushi hui madad karke! Aur kuch chahiye to kabhi bhi poochiye.",
    "hi": "मदद करके खुशी हुई! और कुछ चाहिए तो कभी भी पूछिए।",
    "de": "Gern geschehen! Frag mich jederzeit, wenn du noch etwas brauchst.",
    "fr": "Avec plaisir ! N'hésitez pas à me demander si vous avez besoin d'autre chose.",
    "es": "¡Con gusto! Pregúntame cuando necesites algo más.",
    "it": "Felice di aiutarti! Chiedimi pure se ti serve altro.",
    "pt": "Fico feliz em ajudar! Pergunte quando precisar de mais alguma coisa.",
    "nl": "Graag gedaan! Vraag het me gerust als je nog iets nodig hebt.",
    "sv": "Varsågod! Fråga mig när som helst om du behöver något mer.",
    "da": "Selv tak! Spørg mig når som helst, hvis du har brug for mere.",
    "no": "Bare hyggelig! Spør meg når som helst hvis du trenger noe mer.",
    "pl": "Cieszę się, że mogłem pomóc! Pytaj śmiało, jeśli potrzebujesz czegoś jeszcze.",
    "cs": "Rádo se stalo! Zeptejte se kdykoli, budete-li potřebovat něco dalšího.",
}

_LONGEST_PHRASE = max(len(p.split()) for p in (*_GREETINGS, *_CLOSINGS))


def _words(text: str) -> list[str]:
    """Lowercase words; punctuation, emoji and a long run of one letter at the end removed.

    Letters and combining marks are kept, so Devanagari vowel signs stay inside "नमस्ते".
    """
    words = []
    for raw in (text or "").casefold().split():
        for part in re.split(r"[,.!?;:]+", raw):
            w = "".join(ch for ch in part if unicodedata.category(ch)[0] in "LM")
            if w:
                words.append(re.sub(r"(.)\1{2,}$", r"\1", w))  # "hiiii" -> "hi", "hellooo" -> "hello"
    return words


def _match(words: list[str]) -> tuple[str, str] | None:
    """(kind, language) when the words are only greetings/thanks (and fillers); None otherwise."""
    kind = language = None
    i = 0
    while i < len(words):
        for size in range(min(_LONGEST_PHRASE, len(words) - i), 0, -1):
            phrase = " ".join(words[i:i + size])
            if phrase in _CLOSINGS:
                # Thanks / bye decide the reply: "hi thanks" is a closing.
                kind, language = "closing", _CLOSINGS[phrase]
                i += size
                break
            if phrase in _GREETINGS:
                if kind is None:
                    kind, language = "greeting", _GREETINGS[phrase]
                i += size
                break
        else:
            if words[i] in _FILLERS and kind is not None:
                i += 1
                continue
            return None
    return (kind, language) if kind else None


def reply(question: str) -> str | None:
    """The friendly reply for a message that is only a greeting or thanks; None for a real question."""
    text = (question or "").strip()
    if not text or len(text) > 60 or "?" in text and len(_words(text)) > 2:
        return None
    found = _match(_words(text))
    if not found:
        return None
    kind, language = found
    replies = _GREETING_REPLY if kind == "greeting" else _CLOSING_REPLY
    return replies.get(language, replies["en"])
