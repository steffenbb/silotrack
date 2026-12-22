"""Mood and theme tags for titles, from the plot vectors.

Each tag is described once in a sentence. Its vector (Cloudflare bge-m3,
the model the plots are read with) is compared with every title's plot
vector in the catalog build (integrations.catalog_build), so tagging the
whole catalog costs one small call per tag, not one per title. A title gets
a tag when its plot is unusually close to the description (z: standard
deviations above the tag's average).

Close calls on popular titles are then checked by a small language model,
a few dozen a day within the day's allowance (integrations.workers_ai);
its yes or no wins in the next catalog build.

Without vectors (not set up, allowance used up, a title without a plot)
nothing breaks: Opdag uses the rules in "fallback" instead.
"""

import hashlib
import json
import logging
import os
import re

from django.core.cache import cache
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)

_GENRE_IN = "t.idx IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
_GENRE_NOT = "t.idx NOT IN (SELECT idx FROM c.title_genres WHERE key IN ({}))"
_KEYWORDS = "list_has_any(list_transform(t.keywords, lambda x: lower(x)), [{}])"

# Wrestling shows' plots read as drama, survival and action: never a mood's title
NOT_WRESTLING = (
    "NOT regexp_matches(coalesce(t.title, ''), '^(WWE|AEW|NXT|IMPACT!)|Wrestl', 'i')"
)

# key: label on the chip, the description the plots are compared with, how
# far above average a plot must be (z), and the rule used without vectors
TAGS = {
    "hyggelig": {
        "label": _("Hyggelig"),
        "text": "A cosy, warm and heartwarming story about friendship, family or a small community; "
        "gentle, comforting and kind.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'comedy', 'family', 'romance'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller', 'crime', 'war'"),
    },
    "feelgood": {
        "label": _("Feel-good"),
        "check": "Feel-good: light, warm and uplifting from start to finish, you leave happy (e.g. Paddington, Mamma Mia!, The Intouchables). Not a dark, sad or violent story with a hopeful moment.",
        "text": "An uplifting feel-good story that leaves you happy and hopeful, with humour, "
        "heart and a happy ending.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'comedy', 'romance', 'music'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller', 'war', 'crime'"),
    },
    "moerk": {
        "label": _("Mørk"),
        "text": "A dark, gritty and bleak story about violence, crime, obsession, guilt or despair.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'thriller', 'crime', 'horror'"),
    },
    "tankevaekkende": {
        "label": _("Tankevækkende"),
        "check": "Thought-provoking: it leaves you pondering big questions of morality, identity, society or meaning (e.g. Arrival, The Truman Show, Eternal Sunshine of the Spotless Mind). Not merely a clever action plot.",
        "text": "A thought-provoking story about big questions: morality, identity, society, "
        "memory or the meaning of life.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'drama'") + " AND t.rating >= 7.3",
    },
    "sandhistorie": {
        "label": _("Sand historie"),
        "text": "Based on a true story: real events and real people, a biography or a historical account.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'based on true story', 'biography', 'based on a true story'"
        ),
    },
    "uhygge": {
        "label": _("Uhyggelig"),
        "text": "A scary horror story with ghosts, monsters, a haunted house, possession and terror.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'horror'"),
    },
    "krimi": {
        "label": _("Krimi og mysterier"),
        "text": "A detective or police investigation of a murder; a mystery full of clues and suspects.",
        "group": "theme",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'crime', 'mystery'"),
    },
    "rummet": {
        "label": _("Rummet"),
        "check": "Space: the story takes place mostly in outer space, on spaceships or other planets (e.g. Interstellar, Star Wars, The Martian, Alien).",
        "text": "Space travel: astronauts, spaceships, alien planets and life among the stars.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'space', 'outer space', 'spacecraft', 'astronaut', 'space travel'"
        ),
    },
    "eventyr": {
        "label": _("Eventyr og magi"),
        "text": "An epic quest through a fantasy world of magic, dragons, wizards and heroes.",
        "group": "theme",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'fantasy'"),
    },
    "dyr": {
        "label": _("Dyr"),
        "check": "Animals: real or animated animals are main characters, or the bond between people and animals is central (e.g. Zootopia, Marley & Me, Babe). Not monsters or dinosaurs as a threat.",
        "text": "A story about animals, dogs, cats, horses or wildlife and their bond with people.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'dog', 'cat', 'horse', 'animal', 'wildlife'"),
    },
    "musik": {
        "label": _("Musik"),
        "check": "Music: musicians, bands, singing or music-making are central (e.g. Whiplash, Bohemian Rhapsody, A Star Is Born, musicals).",
        "text": "A story about music: musicians, a band, singing, concerts and a life on stage.",
        "group": "theme",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'music'"),
    },
    "sport": {
        "label": _("Sport"),
        "check": "Sports: athletes, a team, training and competition drive the story (e.g. Rocky, Ford v Ferrari, Moneyball). Not a story about soldiers, heroes or races of another kind.",
        "text": "A sports story about athletes, training, a team, competition and the big match.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'sport', 'sports', 'football', 'boxing', 'basketball'"
        ),
    },
    # More moods
    "romantisk": {
        "label": _("Romantisk"),
        "check": "Romance: a love story is the heart of it (e.g. The Notebook, Pride & Prejudice, La La Land). Not a story with a love interest on the side.",
        "text": "A romantic love story: two people falling in love, longing, dates, heartbreak and a kiss.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'romance'"),
    },
    "sjov": {
        "label": _("Sjov"),
        "check": "Comedy: made mainly to make you laugh (e.g. The Mask, The Big Lebowski, The Office). Not a drama, crime film or adventure with some jokes.",
        "text": "A hilarious comedy full of jokes, silly situations, awkward misunderstandings and big laughs.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'comedy'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'war', 'drama'"),
    },
    "nervepirrende": {
        "label": _("Nervepirrende"),
        "text": "A tense, suspenseful edge-of-your-seat thriller: danger, a race against time, a chase and a "
        "deadly threat.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'thriller'"),
    },
    "roerende": {
        "label": _("Rørende"),
        "text": "A moving, emotional tearjerker about love, loss, grief, illness and saying goodbye.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'drama'")
        + " AND "
        + _GENRE_IN.format("'romance', 'family'")
        + " AND "
        + _GENRE_NOT.format("'comedy', 'horror', 'thriller'"),
    },
    "inspirerende": {
        "label": _("Inspirerende"),
        "check": "Inspiring: a true underdog story of someone overcoming hardship or the odds to reach a dream (e.g. The Pursuit of Happyness, Rocky, Hidden Figures). Not a superhero or action film.",
        "text": "An inspiring story of an underdog who overcomes the odds, follows a dream and never gives up.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'underdog', 'inspirational', 'overcoming adversity', 'perseverance'"
        ),
    },
    "actionfyldt": {
        "label": _("Actionfyldt"),
        "text": "Non-stop action: fights, shootouts, explosions, car chases and a hero against the villains.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'action'"),
    },
    "episk": {
        "label": _("Episk"),
        "check": "Epic: a grand saga with kingdoms or empires, great battles and a story of enormous scale (e.g. The Lord of the Rings, Gladiator, Game of Thrones).",
        "text": "A grand epic saga of kingdoms and empires, great battles, heroes and a fate spanning generations.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'adventure'")
        + " AND "
        + _GENRE_IN.format("'war', 'history', 'fantasy'"),
    },
    "gaadefuld": {
        "label": _("Gådefuld"),
        "text": "A mind-bending puzzle full of mysteries, secrets and twists, where nothing is what it seems.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'plot twist', 'twist ending', 'mind bending', 'nonlinear timeline', 'secret'"
        ),
    },
    "skaev": {
        "label": _("Skæv og finurlig"),
        "text": "A quirky, offbeat and absurd story with eccentric characters, odd humour and surreal moments.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'absurd', 'quirky', 'surreal', 'black comedy', 'dark comedy', 'eccentric'"
        ),
    },
    "melankolsk": {
        "label": _("Melankolsk"),
        "text": "A quiet, bittersweet and melancholic story about loneliness, longing, memories and lost time.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'loneliness', 'melancholy', 'grief', 'regret', 'nostalgia'"
        ),
    },
    "nostalgisk": {
        "label": _("Nostalgisk"),
        "check": "Nostalgic: a fond look back at childhood or youth in earlier decades, often the 70s, 80s or 90s (e.g. Stranger Things, Stand by Me, The Wonder Years).",
        "text": "A nostalgic look back at childhood and youth in the 1970s, 1980s or 1990s: summers, "
        "friends and first adventures.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'nostalgia', '1980s', '1970s', '1990s', 'childhood'"
        ),
    },
    "barsk": {
        "label": _("Barsk og brutal"),
        "text": "A brutal, violent and raw story of revenge, gangs, war or survival with no mercy.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'revenge', 'violence', 'brutality', 'gang', 'gore'"
        ),
    },
    # More themes
    "opvaekst": {
        "label": _("Opvækst"),
        "check": "Coming of age: a young person growing up and finding themselves is the core (e.g. Lady Bird, Stand by Me, Sex Education). Not every film with a young hero.",
        "text": "A coming-of-age story about teenagers growing up: school, first love, friendship and finding "
        "who you are.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'coming of age', 'teenager', 'high school', 'growing up'"
        ),
    },
    "familieliv": {
        "label": _("Familieliv"),
        "check": "Family life: the relationships within a family are the heart of the story (e.g. Little Miss Sunshine, This Is Us, Modern Family). Not a crime family saga or a story where a family only appears.",
        "text": "A story about family life: parents and children, siblings, marriage, divorce and home.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'family relationships', 'parent child relationship', 'siblings', 'marriage'"
        ),
    },
    "venskab": {
        "label": _("Venskab"),
        "text": "A story about friendship: best friends who stick together through good times and bad.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'friendship', 'best friend', 'friends'"),
    },
    "overnaturligt": {
        "label": _("Overnaturligt"),
        "text": "A supernatural story of witches, vampires, curses, psychic powers and the world beyond.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'supernatural', 'witch', 'vampire', 'curse', 'psychic'"
        ),
    },
    "fremtid": {
        "label": _("Fremtid og dystopi"),
        "check": "The future: set in a future world, a dystopia, with robots or AI, or after the apocalypse (e.g. Blade Runner, The Hunger Games, WALL·E).",
        "text": "A future world: a dystopian society, robots, artificial intelligence or life after the apocalypse.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'dystopia', 'post-apocalyptic future', 'artificial intelligence', 'robot', 'future'"
        ),
    },
    "tidsrejser": {
        "label": _("Tidsrejser"),
        "text": "Time travel: going back to the past or into the future, time loops and changing history.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'time travel', 'time loop', 'time machine'"),
    },
    "superhelte": {
        "label": _("Superhelte"),
        "text": "Superheroes with superpowers who wear costumes and save the world from supervillains.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'superhero', 'superpowers', 'based on comic'"),
    },
    "historisk": {
        "label": _("Historisk"),
        "check": "Historical: set in a past century, with the period itself central (e.g. Gladiator, The Crown, 12 Years a Slave). Not a story set in the recent past or a fantasy world.",
        "text": "A historical drama set centuries ago: kings and queens, courts, costumes and life in the past.",
        "group": "theme",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'history'"),
    },
    "krig": {
        "label": _("Krig"),
        "check": "War: soldiers and fighting in a real-world war, historical or modern (e.g. Saving Private Ryan, Dunkirk, Band of Brothers). Not superhero, fantasy or space battles.",
        "text": "A war story: soldiers at the front, battles, resistance and the cost of war.",
        "group": "theme",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'war'"),
    },
    "kup": {
        "label": _("Kup og røverier"),
        "check": "Heist: a crew plans and pulls off a theft or robbery as the main plot (e.g. Ocean's Eleven, Money Heist, The Italian Job).",
        "text": "A heist: a crew of thieves plans a clever robbery of a bank, a casino or a museum.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'heist', 'robbery', 'bank robbery', 'thief'"),
    },
    "spioner": {
        "label": _("Spioner"),
        "check": "Spies: secret agents, espionage and undercover missions are the main plot (e.g. Casino Royale, Tinker Tailor Soldier Spy, The Americans).",
        "text": "Spies and secret agents on undercover missions: espionage, double agents and conspiracies.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'spy', 'espionage', 'secret agent', 'cia', 'undercover'"
        ),
    },
    "natur": {
        "label": _("Natur og overlevelse"),
        "check": "Nature and wilderness: the wild itself, mountains, oceans, jungles, storms, is central, often survival in it (e.g. The Revenant, Into the Wild, Life of Pi, nature documentaries).",
        "text": "Survival in the wild: wilderness, mountains, the ocean, a storm and nature's power.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'survival', 'wilderness', 'nature', 'mountain', 'ocean'"
        ),
        # The plots alone also find "Survivor Series" (wrestling) and city action films
        "guard": "("
        + _GENRE_IN.format("'adventure', 'documentary', 'drama', 'family', 'animation'")
        + " OR "
        + _KEYWORDS.format(
            "'survival', 'wilderness', 'nature', 'mountain', 'ocean', 'jungle', 'arctic'"
        )
        + ")",
    },
    "mad": {
        "label": _("Mad"),
        "check": "Food and cooking: chefs, restaurants, baking, or food at the heart of the story, comedy or animation included (e.g. Ratatouille, Chef, Cloudy with a Chance of Meatballs). Not a story where people only eat or talk about food.",
        "text": "A story about food: chefs, cooking, restaurants, recipes and the love of a good meal.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'cooking', 'chef', 'restaurant', 'food'"),
    },
    "rejser": {
        "label": _("Rejser"),
        "check": "A journey: travelling, a road trip or a voyage to faraway places is the backbone of the story (e.g. Green Book, Up, The Secret Life of Walter Mitty).",
        "text": "A journey: a road trip, travelling abroad, backpacking and adventures in faraway places.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'road trip', 'travel', 'journey', 'road movie'"),
    },
    "jura": {
        "label": _("Retssager"),
        "check": "Law: courtroom dramas, trials, or a story about lawyers and their cases (e.g. 12 Angry Men, Better Call Saul, Suits). Not a story that only has a hearing or an arrest.",
        "text": "A courtroom drama: lawyers, a trial, a jury, judges and the fight for justice.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'courtroom', 'lawyer', 'trial', 'court case'"),
    },
    "hospital": {
        "label": _("Hospital"),
        "check": "Hospital and medicine: the story mostly follows doctors, nurses or patients at a hospital or clinic (e.g. Grey's Anatomy, House, One Flew Over the Cuckoo's Nest). Not a story whose hero merely is or was a doctor.",
        "text": "Doctors and nurses at a hospital: patients, surgery, emergencies and life and death.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'hospital', 'doctor', 'nurse', 'medical drama'"),
    },
    "boernevenlig": {
        "label": _("Børnevenlig"),
        "text": "A gentle, friendly film for young children and their parents to watch together, "
        "with no violence, scary scenes or bad language.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'family', 'animation'")
        + " AND "
        + _GENRE_NOT.format("'horror', 'thriller', 'crime', 'war'"),
    },
    "voksen": {
        "label": _("Kun for voksne"),
        "check": "For adults only: graphic violence, explicit sex, hard drugs or deeply disturbing content are a major part of it (e.g. The Wolf of Wall Street, Requiem for a Dream). Not a family, superhero or PG-13 adventure.",
        "text": "A mature story for adults only, with graphic violence, sex, drugs, abuse or disturbing scenes.",
        "z": 2.0,
        "fallback": _GENRE_IN.format("'horror', 'war'")
        + " AND "
        + _GENRE_NOT.format("'family', 'animation'"),
    },
    "magi": {
        "label": _("Magi"),
        "text": "A fantasy story with magic: wizards, witches, spells, dragons and enchanted kingdoms.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'magic', 'wizard', 'witch', 'dragon', 'sorcery'"),
    },
    "monstre": {
        "label": _("Monstre"),
        "text": "Monsters and creatures: zombies, vampires, werewolves, giant beasts or aliens hunting people.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'monster', 'zombie', 'vampire', 'werewolf', 'creature'"
        ),
    },
    "overlevelse": {
        "label": _("Overlevelse"),
        "check": "Survival: staying alive against nature, a disaster or being stranded is the main story (e.g. The Martian, Cast Away, The Revenant). Not a hero saving the world.",
        "text": "A fight to survive: stranded, lost in the wild, at sea or after a disaster, against all odds.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'survival', 'stranded', 'shipwreck', 'wilderness'"
        ),
    },
    "katastrofe": {
        "label": _("Katastrofe"),
        "check": "Disaster: a natural or man-made catastrophe and its survivors are the main story (e.g. Titanic, The Impossible, 2012, Twister).",
        "text": "A disaster story: earthquakes, floods, storms, volcanoes, a sinking ship or the end of the world.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'disaster', 'natural disaster', 'apocalypse', 'earthquake', 'tsunami'"
        ),
    },
    "haevn": {
        "label": _("Hævn"),
        "check": "Revenge: getting even with those who did wrong is the main drive of the story (e.g. Kill Bill, John Wick, Gladiator, The Count of Monte Cristo).",
        "text": "A revenge story: someone was wronged and hunts down those responsible.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'revenge', 'vengeance'"),
    },
    "politik": {
        "label": _("Politik"),
        "check": "Politics: governments, elections, politicians and political power are central (e.g. House of Cards, The West Wing, Borgen). Not a spy or action story with a president in it.",
        "text": "Politics and power: elections, governments, presidents, ministers, scandals and intrigue.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'politics', 'election', 'politician', 'president', 'government'"
        ),
    },
    "kunst": {
        "label": _("Kunst"),
        "check": "Art and artists: the story is about making art, painting, writing, acting, dance, and the creative life (e.g. Big Eyes, Black Swan, Birdman).",
        "text": "A story about art and artists: painters, writers, actors, dancers and the creative life.",
        "group": "theme",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'artist', 'painter', 'writer', 'dancer', 'ballet'"
        ),
    },
    "atmosfaerisk": {
        "label": _("Atmosfærisk"),
        "check": "Atmospheric: the mood, setting and slow-building feel are what you remember, more than the plot (e.g. Blade Runner 2049, Twin Peaks, The Witch, Drive). Not simply a dark or exciting story.",
        "text": "A slow, atmospheric and moody story where the setting, the light, the sound and the feeling "
        "of the place carry you along.",
        "z": 2.0,
        "fallback": _KEYWORDS.format("'atmospheric', 'moody', 'neo-noir', 'dreamlike'"),
    },
    "visuel": {
        "label": _("Visuelt imponerende"),
        "check": "Visually stunning: celebrated for its images, cinematography, design or effects (e.g. Avatar, Dune, Life of Pi, Planet Earth). Not just a film with a big budget.",
        "text": "A visually stunning film with breathtaking images, beautiful cinematography, grand landscapes "
        "and spectacular effects.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'visually stunning', 'stylized', 'beautiful cinematography'"
        ),
    },
    "satirisk": {
        "label": _("Satirisk"),
        "check": "Satire or black comedy: it mocks society, politics, the rich, the media or human folly, laughing at what is dark (e.g. Dr. Strangelove, Don't Look Up, Veep, The Death of Stalin). Not a plain comedy.",
        "text": "A satire and black comedy that mocks politics, the rich, the media and society with sharp, "
        "dark humour.",
        "z": 2.0,
        "fallback": _KEYWORDS.format(
            "'satire', 'black comedy', 'dark comedy', 'political satire', 'parody'"
        ),
    },
    "psykologisk": {
        "label": _("Psykologisk"),
        "check": "Psychological: the story lives inside a troubled mind, obsession, mental illness, manipulation or a mind game (e.g. Black Swan, Shutter Island, Gone Girl, Mr. Robot). Not just a thriller with a villain.",
        "text": "A psychological story about a troubled mind: obsession, paranoia, manipulation, mental illness "
        "and what is real and what is not.",
        "group": "theme",
        "z": 2.4,  # the plot alone reaches it too easily (Batman as mafia, Interstellar as aliens)
        "fallback": _KEYWORDS.format(
            "'psychological thriller', 'mental illness', 'paranoia', 'obsession', 'mind game'"
        ),
    },
    "bander": {
        "label": _("Bander og mafia"),
        "check": "Gangs and organised crime: the mafia, gangsters, cartels or street gangs and their world are the main story (e.g. The Godfather, Goodfellas, Peaky Blinders, Narcos). Not a single criminal or a police procedural.",
        "text": "Gangsters and organised crime: the mafia, a drug cartel or a street gang, loyalty, power "
        "and betrayal in the underworld.",
        "group": "theme",
        "z": 2.6,  # the plot alone reaches it too easily (Batman as mafia, Interstellar as aliens)
        "fallback": _KEYWORDS.format(
            "'mafia', 'gangster', 'organized crime', 'drug cartel', 'gang'"
        ),
    },
    "rumvaesner": {
        "label": _("Rumvæsner"),
        "check": "Aliens: beings from another world are central, as invaders, visitors or friends (e.g. Alien, Arrival, E.T., Independence Day, The X-Files). Not a space story without aliens.",
        "text": "Aliens from another world: first contact, an alien invasion, a UFO, extraterrestrial "
        "visitors and creatures from outer space.",
        "group": "theme",
        "z": 2.6,  # the plot alone reaches it too easily (Batman as mafia, Interstellar as aliens)
        "fallback": _KEYWORDS.format(
            "'alien', 'alien invasion', 'extraterrestrial', 'ufo', 'first contact'"
        ),
    },
    # No chip of its own: it widens Opdag's Christmas theme (discover.christmas_where)
    "jul": {
        "label": _("Jul"),
        "text": "A Christmas story: Santa Claus, Christmas Eve, presents, elves and the holiday spirit.",
        "z": 3.0,
        "fallback": "false",
        "chip": False,
    },
}
# Evidence beyond the plot: TMDB keywords, MovieLens users' tags and Trakt's genres (all
# lower case; Trakt's as "trakt:holiday", as TMDB's keyword "holiday" means a trip) that say a title has the tag. The catalog keeps a tag on two of them, or on
# one with a plot leaning that way (catalog_build._tags), so titles whose plot alone falls
# short of the bar still get it, and titles without a plot vector get tags at all.
EVIDENCE = {
    "hyggelig": (
        "heartwarming",
        "feel-good",
        "cozy",
        "cosy",
        "wholesome",
        "small town",
        "touching",
        "cute",
        "comfort",
        "sweet",
        "charming",
        "village life",
    ),
    "feelgood": (
        "feel-good",
        "feel good",
        "feel-good movie",
        "heartwarming",
        "uplifting",
        "happy ending",
        "cheerful",
    ),
    "moerk": (
        "dark",
        "bleak",
        "disturbing",
        "neo-noir",
        "film noir",
        "film-noir",
        "gritty",
        "nihilism",
        "depressing",
    ),
    "tankevaekkende": (
        "thought-provoking",
        "philosophical",
        "social commentary",
        "intelligent",
        "existentialism",
        "philosophy",
        "moral dilemma",
        "ethics",
        "identity",
        "meaning of life",
    ),
    "sandhistorie": (
        "based on true story",
        "based on a true story",
        "true story",
        "biography",
        "biographical",
        "biopic",
        "based on real events",
    ),
    "uhygge": (
        "horror",
        "creepy",
        "scary",
        "haunted house",
        "ghosts",
        "slasher",
        "possession",
        "trakt:horror",
    ),
    "krimi": (
        "detective",
        "murder investigation",
        "serial killer",
        "police investigation",
        "whodunit",
        "murder mystery",
        "police detective",
        "private detective",
        "investigation",
        "cold case",
        "nordic noir",
        "police procedural",
    ),
    "rummet": (
        "space",
        "outer space",
        "spacecraft",
        "astronaut",
        "space travel",
        "spaceship",
        "space opera",
    ),
    "eventyr": (
        "fantasy world",
        "quest",
        "fairy tale",
        "sword and sorcery",
        "mythology",
    ),
    "dyr": (
        "dog",
        "cat",
        "horse",
        "animal",
        "wildlife",
        "talking animals",
        "animals",
        "anthropomorphism",
    ),
    "musik": (
        "musical",
        "music",
        "musician",
        "singer",
        "rock and roll",
        "concert",
        "trakt:musical",
    ),
    "sport": (
        "sport",
        "sports",
        "football",
        "boxing",
        "basketball",
        "baseball",
        "soccer",
        "olympics",
        "trakt:sports",
        "trakt:sporting-event",
    ),
    "romantisk": (
        "romance",
        "romantic comedy",
        "love story",
        "romantic",
        "falling in love",
        "chick flick",
    ),
    "sjov": (
        "funny",
        "hilarious",
        "slapstick",
        "witty",
        "humorous",
        "parody",
        "spoof",
        "stand-up comedy",
    ),
    "nervepirrende": (
        "tense",
        "suspense",
        "suspenseful",
        "intense",
        "edge of your seat",
        "cat and mouse",
        "race against time",
        "hostage",
        "manhunt",
        "trakt:suspense",
    ),
    "roerende": (
        "emotional",
        "touching",
        "tearjerker",
        "bittersweet",
        "sad",
        "moving",
        "tear jerker",
        "grief",
        "terminal illness",
        "loss of loved one",
    ),
    "inspirerende": (
        "underdog",
        "inspirational",
        "overcoming adversity",
        "perseverance",
        "inspiring",
        "against all odds",
    ),
    "actionfyldt": ("action", "car chase", "martial arts", "shootout", "action hero"),
    "episk": (
        "epic",
        "epic battle",
        "sword and sandal",
        "grand scale",
        "epic fantasy",
        "saga",
        "war epic",
    ),
    "gaadefuld": (
        "plot twist",
        "twist ending",
        "mind bending",
        "mindfuck",
        "nonlinear timeline",
        "nonlinear",
        "puzzle",
        "enigmatic",
    ),
    "skaev": (
        "absurd",
        "quirky",
        "surreal",
        "black comedy",
        "dark comedy",
        "eccentric",
        "weird",
        "surrealism",
    ),
    "melankolsk": (
        "loneliness",
        "melancholy",
        "grief",
        "regret",
        "melancholic",
        "bittersweet",
        "depressing",
    ),
    "nostalgisk": (
        "nostalgia",
        "nostalgic",
        "1980s",
        "1970s",
        "1990s",
        "childhood",
        "childhood memories",
    ),
    "barsk": (
        "revenge",
        "violence",
        "brutality",
        "gang",
        "gore",
        "violent",
        "brutal",
        "gritty",
        "torture",
    ),
    "opvaekst": (
        "coming of age",
        "teenager",
        "high school",
        "growing up",
        "teen",
        "teen movie",
        "adolescence",
    ),
    "familieliv": (
        "family relationships",
        "parent child relationship",
        "siblings",
        "marriage",
        "family drama",
        "father son relationship",
        "mother daughter relationship",
        "dysfunctional family",
    ),
    "venskab": (
        "friendship",
        "best friend",
        "friends",
        "buddy",
        "unlikely friendship",
        "male friendship",
        "female friendship",
        "buddy comedy",
        "childhood friends",
    ),
    "overnaturligt": (
        "supernatural",
        "witch",
        "vampire",
        "curse",
        "psychic",
        "ghosts",
        "paranormal",
        "demon",
        "supernatural power",
        "afterlife",
        "medium",
    ),
    "fremtid": (
        "dystopia",
        "post-apocalyptic future",
        "artificial intelligence",
        "dystopian",
        "cyberpunk",
    ),
    "tidsrejser": (
        "time travel",
        "time loop",
        "time machine",
        "time paradox",
        "time traveler",
        "alternate timeline",
    ),
    "superhelte": (
        "superhero",
        "superpowers",
        "based on comic",
        "marvel",
        "dc comics",
        "super power",
        "trakt:superhero",
    ),
    "historisk": (
        "period piece",
        "historical",
        "history",
        "19th century",
        "18th century",
        "medieval",
        "costume drama",
        "period drama",
        "historical drama",
        "historical fiction",
        "17th century",
        "16th century",
        "ancient rome",
    ),
    "krig": (
        "war",
        "world war ii",
        "world war i",
        "vietnam war",
        "war film",
        "trakt:war",
    ),
    "kup": ("heist", "robbery", "bank robbery", "thief", "con artist", "caper"),
    "spioner": ("spy", "espionage", "secret agent", "cia", "mi6", "kgb"),
    "natur": (
        "survival",
        "wilderness",
        "nature",
        "mountain",
        "ocean",
        "nature documentary",
        "wildlife",
        "jungle",
        "arctic",
        "national park",
    ),
    "mad": (
        "cooking",
        "chef",
        "restaurant",
        "food",
        "cooking competition",
        "baking",
        "cooking show",
        "cuisine",
    ),
    "rejser": ("road trip", "travel", "road movie", "trakt:road"),
    "jura": (
        "courtroom",
        "lawyer",
        "trial",
        "court case",
        "courtroom drama",
        "legal drama",
        "attorney",
        "legal thriller",
    ),
    "hospital": ("hospital", "nurse", "medical drama", "surgeon"),
    "boernevenlig": ("pixar", "family film", "talking animals", "children's film"),
    "voksen": (
        "nudity (topless)",
        "nudity (full frontal)",
        "sex",
        "erotic",
        "drugs",
        "graphic violence",
    ),
    "magi": ("magic", "wizard", "witch", "dragon", "sorcery", "magical", "spell"),
    "monstre": (
        "monster",
        "zombie",
        "vampire",
        "werewolf",
        "creature",
        "zombies",
        "kaiju",
    ),
    "overlevelse": (
        "survival",
        "stranded",
        "shipwreck",
        "wilderness",
        "survival horror",
        "post-apocalyptic",
    ),
    "katastrofe": (
        "disaster",
        "natural disaster",
        "apocalypse",
        "earthquake",
        "tsunami",
        "disaster movie",
        "trakt:disaster",
    ),
    "haevn": ("revenge", "vengeance", "revenge plot"),
    "politik": (
        "politics",
        "election",
        "politician",
        "president",
        "government",
        "political",
        "political thriller",
        "prime minister",
        "political corruption",
        "white house",
        "parliament",
    ),
    "kunst": ("artist", "painter", "dancer", "ballet", "painting"),
    "atmosfaerisk": (
        "atmospheric",
        "moody",
        "dreamlike",
        "neo-noir",
        "slow burn",
        "eerie",
        "haunting",
        "melancholic",
        "hypnotic",
    ),
    "visuel": (
        "visually stunning",
        "visually appealing",
        "stylized",
        "beautiful cinematography",
        "beautifully shot",
        "great visuals",
    ),
    "satirisk": (
        "satire",
        "satirical",
        "political satire",
        "parody",
        "spoof",
        "social satire",
        "mockumentary",
    ),
    "psykologisk": (
        "psychological thriller",
        "psychological",
        "psychology",
        "mental illness",
        "paranoia",
        "mind game",
        "split personality",
        "dissociative identity disorder",
        "psychopath",
        "unreliable narrator",
        "schizophrenia",
    ),
    "bander": (
        "mafia",
        "gangster",
        "organized crime",
        "drug cartel",
        "gang",
        "street gang",
        "mob boss",
        "yakuza",
        "triad",
        "drug lord",
        "cartel",
        "crime family",
        "mobster",
    ),
    "rumvaesner": (
        "alien",
        "aliens",
        "alien invasion",
        "extraterrestrial",
        "ufo",
        "first contact",
        "alien life-form",
        "alien contact",
        "alien abduction",
    ),
    "jul": (
        "christmas",
        "santa claus",
        "christmas eve",
        "christmas party",
        "trakt:holiday",
        "xmas",
        "christmas tree",
    ),
}


def evidence():
    """{tag: [words]} for the catalog build (EVIDENCE, only tags that exist)."""
    return {key: sorted(set(words)) for key, words in EVIDENCE.items() if key in TAGS}


CHIPS = [key for key, tag in TAGS.items() if tag.get("chip", True)]
MOOD_CHIPS = [key for key in CHIPS if TAGS[key].get("group", "mood") == "mood"]
THEME_CHIPS = [key for key in CHIPS if TAGS[key].get("group") == "theme"]
BORDER = (1.4, 2.6)  # z of a close call (the catalog keeps tags from 1.4)
CHECK_VOTES = 300  # titles at least this many have rated get their tags checked
POPULAR_VOTES = (
    1000  # ...and on these, also the close calls below the bar (they may be missing)
)
CHECKS_PER_RUN = 2400  # one label per question: under a neuron each (Workers Paid: the queue clears in about a day)
CHECK_RESERVE = (
    1200  # neurons of the background share left for new titles' plot vectors
)
CHECK_THREADS = 8
LOCAL_CHECKS_PER_RUN = 15  # ~11 s each on one core: about three minutes an hour
LOCAL_CHECKS_KEY = "tags-local-checks-{day}"
# A second opinion from a larger model on what Opdag shows first: each tag's best-known
# titles the small model said yes to. It catches the yes's the small one gets wrong
# (Inferno in Hospital, Lucy in Voksen) at about 15 neurons a question.
REVIEW_PLACES = 60  # Workers Paid: the larger model looks over more of what Opdag shows
REVIEWS_PER_RUN = 80
UNANSWERED_KEY = (
    "tags-check-unanswered-2"  # {"content_id tag": tries without a yes or no}
)
CHECK_TRIES = 3  # then the label is set aside instead of asked every run
NOT_ASKED = object()
# Past the well-known titles: every other title's tags, best known first, on a daily share of
# the free allowance only (never the month's paid pool), so the rest stays for searches.
REST_SHARE = (
    0.35  # of the day's included neurons (10,000: 3,500 a day, about 4,000 labels)
)
REST_FLOOR = 1500  # free neurons always left for searches and the other background work
REST_PER_RUN = 600  # labels a run, so a day's share spreads over the hours
REST_SPENT_KEY = "tags-rest-neurons-{day}"
# Optional single-day full-speed pass (set TAGS_SPRINT_DAY=YYYY-MM-DD in .env to enable);
# otherwise background work stays within REST_SHARE.
SPRINT_DAY = os.environ.get("TAGS_SPRINT_DAY", "").strip()
SPRINT_NEURONS = 150_000
SPRINT_CHUNK = 1200
SPRINT_THREADS = 12
SPRINT_REBUILD_AFTER = 20_000
SPRINT_SPENT_KEY = "tags-sprint-neurons"
REBUILD_AFTER_CHECKS = 1500  # new checks before the catalog is rebuilt for them
BUILT_KEY = "tags-checks-at-last-build"


def _folder():
    from integrations import plots

    return plots.folder()


def vectors_file():
    """The tags' vectors, read by the catalog build."""
    return _folder() / "tags.json"


def checks_file():
    """The verdicts the catalog build applies: {content id: {tag: true or false}}.

    The current checks (one label a question, CHECK_VERSION) over the first
    round's, which asked all of a title's labels at once and said yes too often;
    those count only until the title's label is asked again.
    """
    return _folder() / "tag_checks.json"


CHECK_VERSION = 2


def _version_file(version):
    return _folder() / f"tag_checks_v{version}.json"


def _read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write(path, found):
    part = path.with_suffix(".part")
    part.write_text(json.dumps(found))
    part.replace(path)


def _first_round():
    """The first round's verdicts, kept aside once (they were the only file)."""
    old = _version_file(1)
    if not old.exists():
        _write(old, _read(checks_file()))
    return _read(old)


def _definition_hash():
    from integrations import workers_ai

    text = (
        json.dumps({k: [t["text"], t["z"]] for k, t in TAGS.items()}, sort_keys=True)
        + workers_ai.EMBED_MODEL
    )
    return hashlib.sha1(text.encode()).hexdigest()[:16]  # noqa: S324 - not for security


def ensure_vectors():
    """Have the tags' vectors on file (one small call when the descriptions change); the path or None."""
    from integrations import workers_ai

    path = vectors_file()
    wanted = _definition_hash()
    try:
        found = json.loads(path.read_text())
        if found.get("hash") == wanted:
            return path
    except (OSError, ValueError):
        found = None
    if not workers_ai.configured():
        return path if found else None
    keys = list(TAGS)
    try:
        vectors = workers_ai.embed_many([TAGS[k]["text"] for k in keys])
    except workers_ai.Unavailable as error:
        logger.info("Tag vectors not made now: %s", error)
        return path if found else None
    body = {
        "hash": wanted,
        "tags": {
            k: {"v": v, "z": TAGS[k]["z"]} for k, v in zip(keys, vectors, strict=True)
        },
    }
    _write(path, body)
    return path


def checks():
    """{content id: {tag: bool}} the language model said (the current round over the first)."""
    return _read(checks_file())


def current_checks():
    """{content id: {tag: bool}} of the current round only."""
    return _read(_version_file(CHECK_VERSION))


def _reviews_file():
    return _folder() / "tag_reviews.json"


def reviews():
    """{content id: {tag: bool}} the larger model said on a second look."""
    return _read(_reviews_file())


def _save_checks(current, reviewed=None):
    _write(_version_file(CHECK_VERSION), current)
    if reviewed is not None:
        _write(_reviews_file(), reviewed)
    merged = {cid: dict(verdicts) for cid, verdicts in _first_round().items()}
    for layer in (current, picks(), reviewed if reviewed is not None else reviews()):
        for cid, verdicts in layer.items():
            merged.setdefault(cid, {}).update(verdicts)
    _write(checks_file(), merged)


def available():
    """Whether the current catalog file has tags."""
    from integrations import catalog_store

    info = catalog_store.info() or {}
    return bool(info.get("plot_tags", info.get("tags")))


def where(key):
    """SQL on t: the titles with this tag, or its rule when the catalog has no tags."""
    tag = TAGS[key]
    if not available():
        return tag["fallback"]
    found = f"t.idx IN (SELECT idx FROM c.title_tags WHERE tag = '{key}' AND keep) AND {NOT_WRESTLING}"
    if tag.get("guard"):
        found += f" AND {tag['guard']}"
    return found


SYSTEM = (
    "You label films and TV series. For each label you are given, answer whether it clearly fits "
    "the title, judging from the description. Reply with JSON only, like "
    '{"label1": true, "label2": false}, using exactly the labels given.'
)

# Plot vectors catch mentions (a surgeon in Doctor Strange, a hearing in Batman v
# Superman), so the check asks whether the title belongs on the label's shelf.
STRICT_SYSTEM = (
    "You label films and TV series for a browsing page, where each label is a shelf people pick "
    "from. Use what you know about the title as well as its description. A label fits when a "
    "viewer choosing that shelf would expect this title there: it is what the title is mainly "
    "about (including the main characters' work, when the story revolves around it), its setting "
    "for most of the story, or its overall mood. A label does NOT fit when it is only mentioned, a "
    "character's past, a single scene or a subplot. When unsure, answer false. Reply with JSON "
    'only, like {"label1": true}, using exactly the labels given.'
)


def _ask(
    title, year, overview, keys, chat=None, *, genres=None, strict=True, again=False
):
    from integrations import workers_ai

    chat = chat or workers_ai.chat
    labels = "\n".join(
        f"- {k}: {TAGS[k].get('check') or TAGS[k]['text']}" for k in keys
    )
    kind = f"\nGenres: {', '.join(genres)}" if genres else ""
    user = f"Title: {title} ({year or '?'}){kind}\nDescription: {(overview or '')[:900]}\n\nLabels:\n{labels}"
    if again:
        # On well-known titles a small model may list its own genres instead
        shape = ", ".join(f'"{k}": true or false' for k in keys)
        user += (
            f"\n\nAnswer only these labels, not genres. Reply exactly like {{{shape}}}."
        )
    answer = chat(
        STRICT_SYSTEM if strict else SYSTEM, user, max_tokens=20 + 12 * len(keys)
    )
    match = re.search(r"\{.*\}", answer, re.DOTALL)
    try:
        found = json.loads(match.group(0)) if match else None
    except ValueError:
        found = None
    if not isinstance(found, dict):
        if not again:
            return _ask(
                title,
                year,
                overview,
                keys,
                chat,
                genres=genres,
                strict=strict,
                again=True,
            )
        _log_unread(title, keys, answer)
        return None
    # The model may spell a label its own way ("atmosfærisk", "Atmospheric" for atmosfaerisk)
    plain = {_plain_key(k): v for k, v in found.items()}
    result = {
        k: plain[_plain_key(k)]
        for k in keys
        if isinstance(plain.get(_plain_key(k)), bool)
    }
    answers = [v for v in found.values() if isinstance(v, bool)]
    if len(keys) == 1 and not result and len(answers) == 1:
        result = {keys[0]: answers[0]}  # one label asked, one answer given
    if not result:
        if not again:
            return _ask(
                title,
                year,
                overview,
                keys,
                chat,
                genres=genres,
                strict=strict,
                again=True,
            )
        _log_unread(title, keys, answer)
    return result


def _log_unread(title, keys, answer):
    """A few answers with no yes or no go to the log, so a pattern can be seen."""
    if (
        cache.add(UNREAD_LOGGED_KEY, 0, 10 * 60)
        or cache.incr(UNREAD_LOGGED_KEY) <= UNREAD_LOG_MAX
    ):
        logger.info(
            "Tag check: no yes or no for %s %s: %r", title, keys, (answer or "")[:300]
        )


UNREAD_LOGGED_KEY = "tags-check-unread-logged"
UNREAD_LOG_MAX = 3


def _plain_key(key):
    key = str(key).strip().lower()
    for letter, plain in (("æ", "ae"), ("ø", "oe"), ("å", "aa")):
        key = key.replace(letter, plain)
    return re.sub(r"[^a-z]", "", key)


def check_close_calls(limit=CHECKS_PER_RUN):
    """Let the language model check tags on well-known titles; how many questions it answered.

    One label per question (asked together, a small model says yes to most of
    them). Every tag of a title at least CHECK_VOTES have rated is asked, the
    best-known titles first, and on titles over POPULAR_VOTES also the close
    calls that fell just below the bar. Cloudflare's model when the day's
    allowance has room, else the small one on this server, a few a run.
    """
    from integrations import catalog_store

    store = catalog_store.get()
    if store is None or not available():
        return 0
    # Two runs at once would ask the same labels and one would save over the other
    if not cache.add(RUNNING_KEY, "1", 30 * 60):
        return 0
    try:
        return _check_with(store, limit)
    finally:
        cache.delete(RUNNING_KEY)


RUNNING_KEY = "tags-check-running"


def _check_with(store, limit):
    from integrations import local_llm, workers_ai

    if workers_ai.background_left() > CHECK_RESERVE:
        # New labels first: second looks are only worth the allowance that is left
        checked = _check(store, limit, None)
        reviewed = _review(store, REVIEWS_PER_RUN)
        if not checked:
            # The well-known titles are done: on to the rest, within their own share
            checked = _check_rest(store)
        return checked + reviewed
    with local_llm.loaded() as chat:
        if chat is None:
            return 0
        asked = _check(store, min(limit, LOCAL_CHECKS_PER_RUN), chat)
    if asked:
        day = LOCAL_CHECKS_KEY.format(day=workers_ai._today())
        cache.add(day, 0, 2 * 24 * 60 * 60)
        cache.incr(day, asked)
    return asked


def rest_spent_today():
    """Neurons the check of the less-known titles used today."""
    from integrations import workers_ai

    return float(cache.get(REST_SPENT_KEY.format(day=workers_ai._today())) or 0)


def rest_left():
    """Neurons the check of the less-known titles may still use today (free allowance only)."""
    from integrations import workers_ai

    if not workers_ai.configured() or workers_ai.out_until():
        return 0.0
    included = workers_ai.included_neurons()
    share = included * REST_SHARE - rest_spent_today()
    free = included - REST_FLOOR - workers_ai.used()
    return max(0.0, min(share, free))


def _check_rest(store):
    """Once the well-known titles are done: the other titles' tags, within rest_left()."""
    from integrations import workers_ai

    left = rest_left()
    if left < 1:
        return 0
    before = workers_ai.used()
    asked = _check(
        store, min(REST_PER_RUN, int(left)), None, votes=0, ceiling=before + left
    )
    spent = max(0.0, workers_ai.used() - before)
    key = REST_SPENT_KEY.format(day=workers_ai._today())
    cache.set(key, rest_spent_today() + spent, 2 * 24 * 60 * 60)
    if asked:
        logger.info(
            "Tag check of less-known titles: %s labels for %.0f neurons", asked, spent
        )
    return asked


def sprinting():
    from django.utils import timezone

    return timezone.localdate().isoformat() <= SPRINT_DAY


def sprint():
    """On SPRINT_DAY: the less-known titles' tags as fast as Cloudflare answers; how many were asked."""
    from integrations import catalog_store, workers_ai

    store = catalog_store.get()
    if (
        not sprinting()
        or store is None
        or not available()
        or not workers_ai.configured()
    ):
        return 0
    if not cache.add(RUNNING_KEY, "sprint", 30 * 60):
        return 0
    total = 0
    try:
        while sprinting():
            spent = float(cache.get(SPRINT_SPENT_KEY) or 0)
            if spent >= SPRINT_NEURONS or workers_ai.background_left() <= CHECK_RESERVE:
                break
            cache.set(RUNNING_KEY, "sprint", 30 * 60)
            before = workers_ai.used()
            asked = _check(
                store,
                SPRINT_CHUNK,
                None,
                votes=0,
                ceiling=before + SPRINT_NEURONS - spent,
                threads=SPRINT_THREADS,
                rebuild_after=SPRINT_REBUILD_AFTER,
            )
            cache.set(
                SPRINT_SPENT_KEY,
                spent + max(0.0, workers_ai.used() - before),
                7 * 24 * 60 * 60,
            )
            total += asked
            logger.info(
                "Tag check sprint: %s labels (%s today), %.0f neurons so far",
                asked,
                total,
                float(cache.get(SPRINT_SPENT_KEY) or 0),
            )
            if not asked:
                break
    finally:
        cache.delete(RUNNING_KEY)
    if total:
        catalog_store.request_build()
    return total


# Titles left with no tag: the model picks up to PICK_MOST shelves from all of them, and
# each pick is then asked on its own like any other label (strict); only a yes is kept.
PICK_MOST = 3
PICK_VOTES = 20  # titles fewer have rated are left (rarely shown)
PICK_CHUNK = 400
PICK_THREADS = 12
PICK_NEURONS = 120_000  # the most the whole pass may spend
PICK_SPENT_KEY = "tags-pick-neurons"
PICK_RUNNING_KEY = "tags-pick-running"
PICK_DONE_KEY = "tags-pick-done"
PICK_REBUILD_EVERY = 5000  # titles picked for before the catalog is rebuilt
PICK_SYSTEM = (
    "You sort films and TV series onto shelves of a browsing page. From the list of shelves, pick "
    f"at most {PICK_MOST} that a viewer choosing that shelf would expect this title on: what it is "
    "mainly about, its setting for most of the story, or its overall mood. Use what you know about "
    "the title as well as its description. Pick none when nothing clearly fits. Reply with JSON only, "
    'like {"shelves": ["key1", "key2"]}, using the keys given.'
)


def _picks_file():
    return _folder() / "tag_picks.json"


def picks():
    """{content id: {tag: bool}}: the shelves the model picked for untagged titles, and the check's verdict."""
    return _read(_picks_file())


_PICK_SQL = """
    SELECT t.content_id, t.title, t.year, t.overview,
           (SELECT list(key) FROM c.title_genres x WHERE x.idx = t.idx) AS genres
    FROM c.titles t
    WHERE coalesce(t.vote_count, 0) >= $votes AND coalesce(t.overview, '') <> ''
      AND NOT EXISTS (SELECT 1 FROM c.title_tags g WHERE g.idx = t.idx AND g.keep)
      AND t.content_id NOT IN (SELECT unnest(strs($done)))
    ORDER BY t.vote_count DESC LIMIT $limit
"""


def _pick(title, year, overview, genres, chat=None):
    """The tag keys the model picks for a title (at most PICK_MOST)."""
    from integrations import workers_ai

    chat = chat or workers_ai.chat
    shelves = "\n".join(f"- {k}: {TAGS[k]['text']}" for k in TAGS)
    kind = f"\nGenres: {', '.join(genres)}" if genres else ""
    user = f"Title: {title} ({year or '?'}){kind}\nDescription: {(overview or '')[:900]}\n\nShelves:\n{shelves}"
    answer = chat(PICK_SYSTEM, user, max_tokens=60)
    match = re.search(r"\{.*\}", answer or "", re.DOTALL)
    try:
        found = json.loads(match.group(0)) if match else None
    except ValueError:
        found = None
    named = found.get("shelves") if isinstance(found, dict) else None
    if not isinstance(named, list):
        return None
    plain = {_plain_key(k): k for k in TAGS}
    keys = []
    for name in named:
        key = plain.get(_plain_key(name))
        if key and key not in keys:
            keys.append(key)
    return keys[:PICK_MOST]


def pick_untagged():
    """Titles with no tag: let the model pick shelves, then check each; how many titles were done."""
    from concurrent.futures import ThreadPoolExecutor

    from integrations import catalog_store, workers_ai

    store = catalog_store.get()
    if (
        store is None
        or not available()
        or not workers_ai.configured()
        or cache.get(PICK_DONE_KEY)
    ):
        return 0
    if not cache.add(PICK_RUNNING_KEY, "1", 30 * 60):
        return 0
    total = since_build = 0
    try:
        while True:
            spent = float(cache.get(PICK_SPENT_KEY) or 0)
            if spent >= PICK_NEURONS or workers_ai.background_left() <= CHECK_RESERVE:
                break
            cache.set(PICK_RUNNING_KEY, "1", 30 * 60)
            found = picks()
            asked_before = current_checks()
            rows = store.rows(
                _PICK_SQL,
                {"votes": PICK_VOTES, "done": list(found), "limit": PICK_CHUNK},
            )
            if not rows:
                cache.set(PICK_DONE_KEY, "1", 7 * 24 * 60 * 60)
                break
            before = workers_ai.used()
            ceiling = before + PICK_NEURONS - spent

            def one(row, ceiling=ceiling, asked_before=asked_before):
                content_id, title, year, overview, genres = row
                if workers_ai.used() >= ceiling:
                    return content_id, None
                try:
                    keys = _pick(title, year, overview, genres)
                    if keys is None:
                        return (
                            content_id,
                            {},
                        )  # no usable reply: don't ask about it again
                    verdicts = {}
                    for key in keys:
                        if key in asked_before.get(content_id, {}):
                            continue  # the check said no to it already
                        answer = _ask(title, year, overview, [key], genres=genres)
                        if answer and key in answer:
                            verdicts[key] = answer[key]
                    return content_id, verdicts
                except workers_ai.Unavailable:
                    return content_id, None
                except Exception:
                    logger.exception("Tag pick failed")
                    return content_id, None

            with ThreadPoolExecutor(max_workers=PICK_THREADS) as pool:
                answers = list(pool.map(one, rows))
            done = 0
            for content_id, verdicts in answers:
                if verdicts is not None:
                    found[content_id] = verdicts
                    done += 1
            cache.set(
                PICK_SPENT_KEY,
                spent + max(0.0, workers_ai.used() - before),
                30 * 24 * 60 * 60,
            )
            if done:
                _write(_picks_file(), found)
                _save_checks(current_checks())
            total += done
            since_build += done
            tagged = sum(1 for cid, v in answers if v and any(v.values()))
            logger.info(
                "Tag picks: %s titles (%s got a tag), %s so far, %.0f neurons",
                done,
                tagged,
                total,
                float(cache.get(PICK_SPENT_KEY) or 0),
            )
            if since_build >= PICK_REBUILD_EVERY:
                catalog_store.request_build()
                since_build = 0
            if not done:
                if workers_ai.used() < ceiling:  # the rest gave no usable reply
                    cache.set(PICK_DONE_KEY, "1", 7 * 24 * 60 * 60)
                break
    finally:
        cache.delete(PICK_RUNNING_KEY)
    if since_build:
        catalog_store.request_build()
    return total


# Well-known titles still with no tag after the small model's picks: the larger model
# (the one whose second look the checks trust) picks their shelves. Its pick is the
# strict judgement, so no separate check follows. It may use the month's paid pool
# too, never the part kept for searches nor what the Danish texts still need today.
KNOWN_VOTES = 300
KNOWN_CHUNK = 120
KNOWN_THREADS = 6
KNOWN_SAMPLE = 12


def _known_file():
    return _folder() / "tag_known_picks.json"


def _known_spare():
    """Background neurons (the day's and the month's pool) new plot vectors and the Danish texts don't need."""
    from integrations import danish_plots, workers_ai

    danish_left = max(
        0.0, danish_plots.DAILY_NEURONS - float(danish_plots.spent_today() or 0)
    )
    return workers_ai.background_left() - CHECK_RESERVE - danish_left


def pick_known(limit=KNOWN_CHUNK, chat=None):
    """Well-known untagged titles: the larger model picks their shelves; how many titles were done."""
    from concurrent.futures import ThreadPoolExecutor

    from integrations import catalog_store, workers_ai

    store = catalog_store.get()
    if store is None or not available() or not workers_ai.configured():
        return 0
    if not cache.add(PICK_RUNNING_KEY, "1", 30 * 60):
        return 0
    if chat is None:

        def chat(system, user, max_tokens=60):
            return workers_ai.ask(
                workers_ai.TEXT_MODEL, system, user, max_tokens, 40, "tag-pick-known"
            )[0]

    try:
        done = _read(_known_file())
        rows = store.rows(
            _PICK_SQL, {"votes": KNOWN_VOTES, "done": list(done), "limit": limit}
        )
        found = picks()
        tagged = asked = 0

        def one(row):
            content_id, title, year, overview, genres = row
            if _known_spare() <= 0:
                return content_id, NOT_ASKED
            try:
                return content_id, _pick(title, year, overview, genres, chat) or []
            except workers_ai.Unavailable as error:
                logger.info("Known-title picks stopped: %s", error)
                return content_id, NOT_ASKED
            except Exception:
                logger.exception("Known-title pick failed")
                return content_id, []

        with ThreadPoolExecutor(max_workers=KNOWN_THREADS) as pool:
            answers = list(pool.map(one, rows))
        for content_id, keys in answers:
            if keys is NOT_ASKED:
                continue
            done[content_id] = keys
            asked += 1
            if keys:
                found[content_id] = dict.fromkeys(keys, True)
                tagged += 1
        if asked:
            _write(_known_file(), done)
        if tagged:
            _write(_picks_file(), found)
            _save_checks(current_checks())
            cache.delete(COVERAGE_KEY)
        if asked:
            logger.info(
                "Known-title picks: %s titles, %s got a tag, %s done in all",
                asked,
                tagged,
                len(done),
            )
        return asked
    finally:
        cache.delete(PICK_RUNNING_KEY)


def known_progress():
    """For the health page: well-known titles the larger model has picked shelves for, and how many got one."""
    from integrations import catalog_store

    done = _read(_known_file())
    found = {
        "done": len(done),
        "tagged": sum(1 for keys in done.values() if keys),
        "sample": [],
    }
    picked = [cid for cid, keys in done.items() if keys]
    store = catalog_store.get() if picked else None
    if store is not None:
        # A spread over the pass (best-known first), so its picks can be judged by eye
        ids = picked[:: max(1, len(picked) // KNOWN_SAMPLE)][:KNOWN_SAMPLE]
        titles = dict(
            store.rows(
                "SELECT content_id, title FROM c.titles WHERE content_id IN (SELECT unnest(strs($ids)))",
                {"ids": ids},
            )
        )
        found["sample"] = [
            {
                "title": titles.get(cid, cid),
                "tags": [TAGS[k].get("label", k) for k in done[cid] if k in TAGS],
            }
            for cid in ids
        ]
    return found


def local_checks_today():
    """Titles the model on this server checked today (health page)."""
    from integrations import workers_ai

    return cache.get(LOCAL_CHECKS_KEY.format(day=workers_ai._today())) or 0


QUEUE_KEY = "tags-check-queue"


def queue():
    """For the health page: labels asked one at a time, how many said no, how many wait (cached 30 min)."""
    from integrations import catalog_store

    found = cache.get(QUEUE_KEY)
    if found is not None:
        return found
    store = catalog_store.get()
    if store is None or not available():
        return None
    current = current_checks()
    verdicts = [yes for found in current.values() for yes in found.values()]
    waiting = store.rows(
        f"SELECT count(*) FROM ({_WAITING_SQL.replace('LIMIT $limit', '')})",
        _waiting_params(current, 0),
    )[0][0]
    rest = (
        store.rows(
            f"SELECT count(*) FROM ({_WAITING_SQL.replace('LIMIT $limit', '')})",
            _waiting_params(current, 0, votes=0),
        )[0][0]
        - waiting
    )
    second = [yes for found in reviews().values() for yes in found.values()]
    found = {
        "asked": len(verdicts),
        "no": sum(1 for yes in verdicts if not yes),
        "waiting": waiting,
        "rest": max(0, rest),
        "rest_today": round(rest_spent_today()),
        "picked": len(picked := picks()),
        "picked_tagged": sum(1 for v in picked.values() if any(v.values())),
        "pick_neurons": round(float(cache.get(PICK_SPENT_KEY) or 0)),
        "reviewed": len(second),
        "overruled": sum(1 for yes in second if not yes),
    }
    cache.set(QUEUE_KEY, found, 30 * 60)
    return found


COVERAGE_KEY = "tags-coverage"
_COVERAGE_SQL = """
    WITH t AS (
        SELECT t.media_type, t.vote_count, coalesce(t.overview, '') <> '' AS told,
               EXISTS (SELECT 1 FROM c.title_tags g WHERE g.idx = t.idx AND g.keep) AS tagged,
               EXISTS (SELECT 1 FROM c.title_tags g WHERE g.idx = t.idx) AS proposed
        FROM c.titles t
    )
    SELECT count(*), count(*) FILTER (WHERE NOT tagged),
           count(*) FILTER (WHERE NOT tagged AND media_type = 'movie'),
           count(*) FILTER (WHERE NOT tagged AND media_type <> 'movie'),
           count(*) FILTER (WHERE NOT tagged AND vote_count >= 300),
           count(*) FILTER (WHERE NOT tagged AND vote_count >= 20 AND vote_count < 300),
           count(*) FILTER (WHERE NOT tagged AND coalesce(vote_count, 0) < 20),
           count(*) FILTER (WHERE NOT tagged AND NOT told),
           count(*) FILTER (WHERE NOT tagged AND proposed)
    FROM t
"""


def coverage():
    """For the health page: titles with no tag kept, and why (cached an hour)."""
    from integrations import catalog_store

    found = cache.get(COVERAGE_KEY)
    if found is not None:
        return found
    store = catalog_store.get()
    if store is None:
        return None
    names = (
        "titles",
        "untagged",
        "movies",
        "series",
        "known",
        "some_votes",
        "few_votes",
        "no_plot",
        "all_said_no",
    )
    found = dict(zip(names, store.rows(_COVERAGE_SQL, {})[0], strict=True))
    cache.set(COVERAGE_KEY, found, 60 * 60)
    return found


# What Opdag shows first is each tag's best-known titles: those go first, every tag
# in turn, the titles that have the tag now (maybe wrongly) before the close calls
# that might be added.
_WAITING_SQL = """
    SELECT content_id, title, year, overview, genres, tag FROM (
        SELECT t.content_id, t.title, t.year, t.overview, t.vote_count,
               (SELECT list(key) FROM c.title_genres x WHERE x.idx = t.idx) AS genres, g.tag,
               row_number() OVER (PARTITION BY g.tag ORDER BY g.keep DESC, t.vote_count DESC) AS place
        FROM c.title_tags g JOIN c.titles t USING (idx)
        WHERE t.vote_count >= $votes AND coalesce(t.overview, '') <> ''
          AND g.tag IN (SELECT unnest(strs($keys)))
          AND (g.z >= $bar OR g.keep OR t.vote_count >= $popular)
          AND (t.content_id || ' ' || g.tag) NOT IN (SELECT unnest(strs($done)))
    )
    ORDER BY place, vote_count DESC LIMIT $limit
"""


def _waiting_params(current, limit, votes=CHECK_VOTES):
    unanswered = [
        key
        for key, tries in (cache.get(UNANSWERED_KEY) or {}).items()
        if tries >= CHECK_TRIES
    ]
    params = {
        "votes": votes,
        "popular": POPULAR_VOTES,
        "bar": min(t["z"] for t in TAGS.values()),
        "keys": list(TAGS),
        "done": [
            f"{cid} {tag}"
            for layer in (current, picks())
            for cid, found in layer.items()
            for tag in found
        ]
        + unanswered,
    }
    return params | {"limit": limit} if limit else params


def _waiting(store, limit, votes=CHECK_VOTES):
    """(content id, title, year, overview, genres, tag) still to ask, best-known titles first."""
    return store.rows(_WAITING_SQL, _waiting_params(current_checks(), limit, votes))


_REVIEW_SQL = """
    SELECT content_id, title, year, overview, genres, tag FROM (
        SELECT t.content_id, t.title, t.year, t.overview, t.vote_count, g.tag,
               (SELECT list(key) FROM c.title_genres x WHERE x.idx = t.idx) AS genres,
               row_number() OVER (PARTITION BY g.tag ORDER BY t.vote_count DESC) AS place
        FROM c.title_tags g JOIN c.titles t USING (idx)
        WHERE g.keep AND g.tag IN (SELECT unnest(strs($keys)))
    )
    WHERE place <= $places AND coalesce(overview, '') <> ''
      AND (content_id || ' ' || tag) IN (SELECT unnest(strs($yes)))
      AND (content_id || ' ' || tag) NOT IN (SELECT unnest(strs($done)))
    ORDER BY place, vote_count DESC LIMIT $limit
"""


def _review(store, limit):
    """Let the larger model look again at the small one's yes on each tag's top titles."""
    from integrations import workers_ai

    current = current_checks()
    reviewed = reviews()
    rows = store.rows(
        _REVIEW_SQL,
        {
            "keys": list(TAGS),
            "places": REVIEW_PLACES,
            "limit": limit,
            "yes": [
                f"{cid} {tag}"
                for cid, found in current.items()
                for tag, yes in found.items()
                if yes
            ],
            "done": [
                f"{cid} {tag}" for cid, found in reviewed.items() for tag in found
            ],
        },
    )

    def chat(system, user, max_tokens=80):
        return workers_ai.ask(
            workers_ai.TEXT_MODEL, system, user, max_tokens, 40, "tag-review"
        )[0]

    asked = 0
    for content_id, title, year, overview, genres, tag in rows:
        if workers_ai.background_left() <= CHECK_RESERVE:
            break
        try:
            verdict = _ask(title, year, overview, [tag], chat, genres=genres)
        except workers_ai.Unavailable as error:
            logger.info("Tag review stopped: %s", error)
            break
        except Exception:
            logger.exception("Tag review failed")
            continue
        if verdict and tag in verdict:
            reviewed.setdefault(content_id, {})[tag] = verdict[tag]
            asked += 1
    if asked:
        _save_checks(current, reviewed)
    return asked


def _check(
    store,
    limit,
    chat,
    votes=CHECK_VOTES,
    ceiling=None,
    threads=CHECK_THREADS,
    rebuild_after=REBUILD_AFTER_CHECKS,
):
    from concurrent.futures import ThreadPoolExecutor

    from integrations import catalog_store, workers_ai

    current = current_checks()
    rows = _waiting(store, limit, votes)

    def ask(row):
        _content_id, title, year, overview, genres, tag = row
        if chat is None and workers_ai.background_left() <= CHECK_RESERVE:
            return row, NOT_ASKED
        if ceiling is not None and workers_ai.used() >= ceiling:
            return row, NOT_ASKED
        try:
            return row, _ask(title, year, overview, [tag], chat, genres=genres) or {}
        except workers_ai.Unavailable as error:
            logger.info("Tag check stopped: %s", error)
        except Exception:
            logger.exception("Tag check failed")
        return row, NOT_ASKED

    # The server's own model runs one at a time; Cloudflare's answers a few at once
    if chat is None:
        with ThreadPoolExecutor(max_workers=threads) as pool:
            answers = list(pool.map(ask, rows))
    else:
        answers = [ask(row) for row in rows]
    asked = 0
    unanswered = cache.get(UNANSWERED_KEY) or {}
    missed = 0
    for (content_id, *_rest, tag), verdict in answers:
        if verdict is NOT_ASKED:
            continue
        if tag in verdict:
            current.setdefault(content_id, {})[tag] = verdict[tag]
            unanswered.pop(f"{content_id} {tag}", None)
            asked += 1
        else:
            # No yes or no in the answer: asked again a few runs, then set aside
            key = f"{content_id} {tag}"
            unanswered[key] = unanswered.get(key, 0) + 1
            missed += 1
    if missed:
        logger.info(
            "Tag check: %s of %s answers had no yes or no", missed, len(answers)
        )
        cache.set(UNANSWERED_KEY, unanswered, 60 * 24 * 60 * 60)
        cache.delete(QUEUE_KEY)
    if asked:
        _save_checks(current)
        total = sum(len(v) for v in current.values())
        if total - (cache.get(BUILT_KEY) or 0) >= rebuild_after:
            cache.set(BUILT_KEY, total, None)
            catalog_store.request_build()
    return asked


def summary(examples=3):
    """For the health page: per tag, how many titles have it and a few well-known ones."""
    from integrations import catalog_store

    store = catalog_store.get()
    if store is None or not available():
        return []
    rows = store.rows(
        """
        SELECT g.tag, count(*) FILTER (WHERE g.keep), count(*) FILTER (WHERE g.checked),
               list(t.title ORDER BY t.vote_count DESC) FILTER (WHERE g.keep)
        FROM c.title_tags g JOIN c.titles t USING (idx) GROUP BY g.tag ORDER BY g.tag
        """,
    )
    return [
        {
            "tag": tag,
            "label": TAGS.get(tag, {}).get("label", tag),
            "count": n,
            "checked": c,
            "examples": (names or [])[:examples],
        }
        for tag, n, c, names in rows
    ]
