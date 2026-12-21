"""The FAQ page: how TrackHyggeren and its Silo sync work.

The answers are written in Danish, the language TrackHyggeren runs in. They
are our own fixed text, so they may hold simple HTML (links, lists, bold).
The admin section is only shown to staff.
"""

from email.utils import parseaddr

from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils import translation

from app import faq_en

SILO = settings.SILO_URL


def sections(user):
    """Return the FAQ as a list of sections, each with questions and answers."""
    integrations = reverse("integrations")
    latest = reverse("latest_tracked")
    if not (translation.get_language() or "da").startswith("da"):
        faq = faq_en.sections(integrations, latest, reverse("wrapped"))
    else:
        faq = _danish(integrations, latest)
    _add_admin(user, faq)
    return faq


def _danish(integrations, latest):
    """The users' sections in Danish."""
    return [
        {
            "id": "kom-i-gang",
            "title": "Kom i gang",
            "items": [
                (
                    "Hvad er TrackHyggeren?",
                    "TrackHyggeren er din personlige dagbog over alt, du ser på "
                    f'<a href="{SILO}" target="_blank" rel="noopener">Hyggeren</a> '
                    "(Silo). Hver film og hvert afsnit, du ser færdigt, bliver "
                    "registreret automatisk, så du kan se din historik, statistik, "
                    "bedømmelser og hvad du har planlagt at se. TrackHyggeren er "
                    "bygget på det åbne projekt Yamtrack og tilpasset til Silo.",
                ),
                (
                    "Hvordan opretter jeg en konto?",
                    "Kun Silo-brugere kan oprette sig. På login-siden vælger du "
                    "<b>Opret en konto med din Silo-nøgle</b>. Du laver en API-nøgle "
                    "i Silo (Indstillinger → API-nøgler) og sætter flueben ved de "
                    "tre adgange under <b>Adgang</b>:"
                    "<ul><li>“Gennemse det, profilen kan se…”</li>"
                    "<li>“Læs profilens visningshistorik…”</li>"
                    "<li>“Markér titler som set eller ikke set…”</li></ul>"
                    "Indsæt nøglen (den starter med <code>sa_</code>), vælg "
                    "brugernavn og adgangskode, og vælg derefter din Silo-profil. "
                    "Almindelig tilmelding uden Silo-nøgle er slået fra.",
                ),
                (
                    "Hvad sker der lige efter, jeg har forbundet Silo?",
                    "Forsiden viser en kort guide, indtil forbindelsen er på "
                    "plads. Derefter begynder TrackHyggeren at følge med i det, "
                    "du ser fra nu af. Vil du også have din tidligere historik "
                    f'med, så tryk <b>Importér historik fra Silo</b> under <a href="{integrations}">'
                    "Indstillinger → Integrationer</a>.",
                ),
                (
                    "Kan jeg logge ind med min Silo-adgangskode?",
                    "Ja. TrackHyggeren spørger Silo, når du logger ind. Har du "
                    "skiftet adgangskode i Silo, virker den nye her med det samme, "
                    "og TrackHyggeren husker den. Samtidig fornyes din Silo-nøgle, "
                    "hvis den er holdt op med at virke.",
                ),
                (
                    "Kan andre i min husstand få deres egen TrackHyggeren-konto?",
                    "Ja, hvis de har deres egen profil på din Silo-konto. På siden "
                    "<b>Kom i gang</b> trykker du <b>Tilføj min husstands profiler</b> "
                    "og skriver din Silo-adgangskode. Hver profil får en konto med "
                    "profilens navn og samme adgangskode som din. Profiler med "
                    "PIN-kode springes over.",
                ),
                (
                    "Hvad er siden “Kom i gang”?",
                    "Links til Silo-appen og Jellyfin-appen, dine egne "
                    "Jellyfin-oplysninger og Silos indstillinger. Nederst kan du "
                    "nulstille din Silo-startskærm til Hyggerens: rækker i en god "
                    "rækkefølge, de samme på bibliotekssiderne og plakater med "
                    "opløsning, sprog og bedømmelse.",
                ),
                (
                    "Hvilke medietyper kan jeg følge?",
                    "Film, serier, anime og bøger. Manga, tegneserier, spil og "
                    "brætspil er skjult, fordi de ikke findes i Silo.",
                ),
            ],
        },
        {
            "id": "synkronisering",
            "title": "Synkronisering med Silo",
            "items": [
                (
                    "Hvordan kommer det, jeg ser i Silo, ind i TrackHyggeren?",
                    "En lille tjeneste, <b>broen</b>, kører ved siden af "
                    "TrackHyggeren. Hvert minut beder den TrackHyggeren om at "
                    "hente dine seneste visninger fra Silo. Når Silo markerer en "
                    "film eller et afsnit som set, står den derfor i TrackHyggeren "
                    "inden for cirka et minut. Hvert kvarter laver TrackHyggeren "
                    "desuden en ekstra gennemgang, der også fanger noget, der "
                    "skulle være gledet forbi, og opdaterer bedømmelser og "
                    "huskeliste.",
                ),
                (
                    "Hvad med det, jeg er gået i gang med, men ikke har set færdigt?",
                    "En film, du har startet i Silo, står som <b>I gang</b> her, og "
                    "når du ser den færdig, bliver den markeret som set. Starter "
                    "du et afsnit af en serie, står serien som <b>I gang</b>, men "
                    "afsnittet tæller først som set, når du har set det færdigt. "
                    "En film eller serie, du allerede har set færdig, bliver ikke "
                    "sat tilbage til I gang, bare fordi du starter den igen.",
                ),
                (
                    "Hvad sker der, når jeg genser noget?",
                    "Et gensyn bliver registreret som et nyt gensyn med sin egen "
                    "dato, så din historik viser alle gange, du har set det. Ser "
                    "Silo den samme titel som set flere gange inden for et "
                    "kvarter, tæller det kun som én visning.",
                ),
                (
                    "Hvad gør “Importér historik fra Silo”?",
                    "Den henter hele din visningshistorik fra Silo på én gang. "
                    "Titler, du allerede har registreret, bliver ikke registreret "
                    "igen. En statuslinje viser, hvor langt importen er. En stor "
                    "historik kan tage et stykke tid, og du kan bruge "
                    "TrackHyggeren imens. Der kører kun én import ad gangen pr. "
                    "bruger.",
                ),
                (
                    "Hvad gør “Importér historik til Silo”?",
                    "Den går den anden vej: alt, du har set i TrackHyggeren (fx "
                    "fra en import fra Trakt), bliver markeret som set i Silo. "
                    "Det virker kun for titler, der findes i Silos bibliotek. "
                    "Titler, der allerede er markeret som set i Silo, bliver "
                    "ikke rørt.",
                ),
                (
                    "Bliver mine bedømmelser synkroniseret?",
                    "Ja, begge veje, når <b>Synkronisér bedømmelser</b> er slået "
                    "til. Bedømmer du en film eller serie i Silo (1–10), får den "
                    "samme bedømmelse her, og bedømmer du den her, sendes "
                    "bedømmelsen til Silo. Fjerner du en bedømmelse her, fjernes "
                    "den også i Silo.",
                ),
                (
                    "Hvordan hænger Silos huskeliste sammen med Planlagt?",
                    "Når <b>Synkronisér huskeliste</b> er slået til, bliver film "
                    "og serier på din huskeliste i Silo lagt i <b>Planlagt</b> "
                    "her, hvis du ikke allerede følger dem. En serie, du allerede "
                    "er i gang med eller har set, bliver ikke ændret. Sætter du "
                    "selv noget som Planlagt her, kommer det på din huskeliste i "
                    "Silo. Slå indstillingen fra, hvis du vil holde de to adskilt.",
                ),
                (
                    "Hvad gør indstillingerne for “Markér som set” og “Markér som ikke set”?",
                    "Markerer du selv noget som set i Silo (en film, et afsnit, "
                    "en sæson eller en hel serie), bliver det også markeret her. "
                    "“Markér som ikke set” fjerner din seneste visning her, når "
                    "du markerer noget som ikke set i Silo. Den kan altså slette "
                    "historik, og derfor kan du slå den fra.",
                ),
                (
                    "Hvad er “Umatchede titler”?",
                    "Titler fra Silo, som TrackHyggeren ikke kunne finde på TMDB "
                    "(filmdatabasen, som TrackHyggeren henter titler og plakater "
                    "fra), eller som ikke længere findes i Silo. De står på "
                    "listen under Integrationer med en forklaring. Tryk "
                    "<b>Prøv igen</b>, når titlen er rettet i Silo.",
                ),
                (
                    "Hvorfor dukker der nye sæsoner op i Planlagt?",
                    "Når en serie, du har set færdig, får en ny sæson, bliver "
                    "serien åbnet igen, og den nye sæson lagt i Planlagt, så du "
                    "ikke går glip af den. Det sker kun for sæsoner efter den "
                    "sidste, du følger. Sæsoner, du har sprunget over midt i "
                    "serien, bliver ikke tilføjet.",
                ),
                (
                    "Hvad hvis Silo ikke længere tager imod min nøgle?",
                    "Så står der en besked under Integrationer, og "
                    "synkroniseringen holder pause. Lav en ny nøgle i Silo og "
                    "forbind igen. Din historik i TrackHyggeren bliver liggende.",
                ),
                (
                    "Hvad sker der, hvis jeg afbryder forbindelsen?",
                    "TrackHyggeren holder op med at hente fra og sende til Silo. "
                    "Alt, du allerede har registreret, bliver liggende, og du kan "
                    "forbinde igen når som helst.",
                ),
            ],
        },
        {
            "id": "forsiden",
            "title": "Forsiden og titelsider",
            "items": [
                (
                    "Hvad er “Afspiller nu” øverst på forsiden?",
                    "Det, du ser i Silo lige nu, med plakat og hvor langt du er. "
                    "Feltet opdateres hvert 15. sekund. Står afspilningen stille "
                    "i omkring 45 sekunder, vises den som <b>På pause</b>, også "
                    "når du har sat på pause, men stadig har Silo-appen åben. "
                    "Har den stået stille i en time, forsvinder den fra "
                    "forsiden.",
                ),
                (
                    "Hvad er “Fortsæt i Silo”?",
                    "Den samme Fortsæt-række, som du har i Silo: film og afsnit, "
                    "du er halvvejs igennem, og det næste afsnit af serier, du er "
                    "i gang med. Det første vises som et stort kort med billede og "
                    "en <b>Fortsæt</b>-knap, resten som en række plakater. Tryk på "
                    "et kort for at fortsætte i Silo.",
                ),
                (
                    "Hvad er “Nye afsnit klar til dig”?",
                    "Serier, du har set inden for de seneste måneder, hvor Silo "
                    "allerede har det næste afsnit, du ikke har set. Kortet viser, "
                    "hvor mange nye afsnit der venter, og afspiller det næste "
                    "direkte i Silo.",
                ),
                (
                    "Hvad er “Kommende afsnit”?",
                    "Afsnit af serier, du følger, som udkommer inden for de næste "
                    "tre uger, med dagen (I dag, I morgen, ugedag eller dato). Tryk "
                    "på kortet for at åbne serien.",
                ),
                (
                    "Hvad er “Hvad syntes du?”",
                    "Film og serier, du har set færdig inden for de seneste dage "
                    "og ikke har bedømt. Tryk et tal fra 1 til 10, så gemmes "
                    "bedømmelsen her og i Silo, hvor den gør anbefalingerne "
                    "bedre. <b>Spring over</b> fjerner spørgsmålet.",
                ),
                (
                    "Hvad er “Populært på Hyggeren denne uge”?",
                    "De titler, flest TrackHyggeren-brugere har set de seneste 7 "
                    "dage. Der står kun, hvor mange der har set dem, aldrig hvem.",
                ),
                (
                    "Hvad er “Fordi du så …”?",
                    "Forslag ud fra to af dine seneste favoritter: titler, du "
                    "har givet en høj bedømmelse eller set for nylig. Der vises "
                    "kun titler, som Silo har, og som du ikke allerede har på "
                    "TrackHyggeren. Første gang tager rækken et øjeblik om at "
                    "dukke op, og derefter opdateres den et par gange om dagen.",
                ),
                (
                    "Hvad er “Nyt på Hyggeren til dig”?",
                    "Titler, Hyggeren har fået for nylig, valgt ud fra de genrer, "
                    "du plejer at se. Der vises kun titler fra de biblioteker, du "
                    "har adgang til i Silo, og ikke noget, du allerede har set "
                    "eller har på TrackHyggeren.",
                ),
                (
                    "Hvad er “Anbefalet af dine venner”?",
                    "Titler, dine venner har anbefalet til dig, med deres hilsen, "
                    "hvis de skrev en. Tryk på krydset for at fjerne en anbefaling "
                    "fra forsiden.",
                ),
                (
                    "Hvad er “Dine venner ser”?",
                    "Det, dine venner har set de seneste to uger, med det nyeste "
                    "først og hvem der så det. Kun venner, der viser deres "
                    "aktivitet, er med.",
                ),
                (
                    "Hvad er en “Milepæl”?",
                    "Et kort, der dukker op på forsiden, når du runder fx 50 film, "
                    "1.000 afsnit, 10 færdige serier eller 30 dage i træk med noget "
                    "set. Luk det med krydset. Dine milepæle vises også som "
                    "<b>Mærker</b> på din side hos dine venner.",
                ),
                (
                    "Hvad er “Står stille”?",
                    "Serier, du står som i gang med, men ikke har set noget af i "
                    "over tre måneder. Vælg <b>Fortsæt</b> for at åbne serien, "
                    "<b>Sæt på pause</b>, <b>Drop</b> eller <b>Ikke nu</b>. "
                    "Fortsæt og Ikke nu holder serien væk fra kortet i to måneder. "
                    "Når du rydder op, passer dine forslag og din statistik bedre.",
                ),
                (
                    "Hvor er “I gang” blevet af?",
                    "Forsiden viser nu kun <b>Planlagt</b>. Det, du er i gang med, "
                    "finder du under hver type i menuen (fx Serier og Film) og i "
                    "Fortsæt i Silo.",
                ),
                (
                    "Hvad viser “I Silo”-boksen på en titelside?",
                    "Har Silo titlen, står der, hvad Silo har: 4K, HDR, dansk tale "
                    "og danske undertekster samt lyd- og undertekstsprog. På en "
                    "serie står der, hvor du er nået til, med en knap til næste "
                    "afsnit. Har Silo den ikke, kan du ønske den (se herunder).",
                ),
                (
                    "Hvad gør “Åbn i Silo” på en titelside?",
                    "Den åbner filmen eller serien i Silo. Knappen er der kun, "
                    "når titlen findes i Silos bibliotek.",
                ),
                (
                    "Hvad viser “Senest registreret”?",
                    f'<a href="{latest}">Senest registreret</a> i menuen viser de '
                    "film og afsnit, du senest har set, med det nyeste øverst og "
                    "tidspunktet, du så dem. Det er det hurtigste sted at tjekke, "
                    "at noget fra Silo er kommet med.",
                ),
            ],
        },
        {
            "id": "opdag",
            "title": "Opdag og Silo",
            "items": [
                (
                    "Hvad er Opdag?",
                    '<a href="/opdag">Opdag</a> viser alt i din Silo sorteret efter din '
                    "smag. Hver plakat har et tal (hvor godt den passer til dig), en "
                    "afspil-knap der åbner titlen i Silo, og knapper til <b>Planlagt</b> "
                    "og <b>Ikke interesseret</b>. Under filtrene finder du rækker med "
                    "din smag, folk du følger, filmserier du er i gang med, dine "
                    "venners favoritter, Hyggerens toppliste og skjulte perler.",
                ),
                (
                    "Hvordan regnes procenten ud?",
                    "Ud fra dine stjerner og det du har set. TrackHyggeren kender "
                    "hver titel i Silo på instruktør, manuskript, skuespillere, "
                    "emner, genre, sprog, land og årti, og sjældne ting (en bestemt "
                    "instruktør) vægter mere end almindelige (drama). Det du gav "
                    "mange stjerner, satte som favorit i Silo eller så for nylig, "
                    "trækker op; det du gav få stjerner, droppede eller markerede "
                    "<b>Ikke interesseret</b>, trækker ned. Titlens egen bedømmelse, "
                    "dine venners stjerner og hvad folk med samme smag som dig kunne "
                    "lide, tæller også med. Jo flere titler du giver stjerner, jo "
                    "bedre passer tallet.",
                ),
                (
                    "Hvad betyder “Fordi du kunne lide …” på en plakat?",
                    "Den titel du har set, som forslaget ligner mest, fx samme "
                    "instruktør, samme skuespillere eller samme emne. Det står kun "
                    "på forslag, der passer godt til dig.",
                ),
                (
                    "Kan jeg filtrere og kombinere?",
                    "Ja. Vælg film eller serier, genre, årti, længde, sprog og land, "
                    "eller kun det dine venner har set. Filtrene kan kombineres, og "
                    "adressen kan deles. <b>Kan ønskes</b> viser titler, der ikke er i "
                    "Silo endnu, med en <b>Ønsk</b>-knap. <b>Overrask mig</b> giver ét "
                    "forslag ad gangen med de filtre, du har valgt.",
                ),
                (
                    "Hvad gør Ikke interesseret?",
                    "Titlen forsvinder fra forslag her og i Silo, også fra Silos egne "
                    "anbefalinger. Du kan fortryde med det samme på kortet, eller "
                    "senere på titlens side. Titler du har markeret i Silos apps, "
                    "bliver også skjult her (hver nat).",
                ),
                (
                    "Hvordan følger jeg en instruktør eller skuespiller?",
                    "Tryk på et navn på en titelside, eller søg øverst på Opdag. På "
                    "personens side ser du alt, de har lavet: hvad der er i din Silo, "
                    "hvad du har set, og hvad der kan ønskes. Tryk <b>Følg</b>, så får "
                    "du besked (og et kort på forsiden), når der kommer noget nyt med "
                    "dem i Silo.",
                ),
                (
                    "Hvad er filmserie-boksen på titelsiden?",
                    "Hører en film til en serie (fx en trilogi), viser titelsiden alle "
                    "filmene i rækkefølge, hvilke du har set, og en knap til den næste. "
                    "Opdag viser de serier, du er i gang med.",
                ),
                (
                    "Hvad betyder “Så du den færdig?” på forsiden?",
                    "Stopper du en film i Silo lige før slutningen (typisk under "
                    "rulleteksterne), spørger forsiden dagen efter. <b>Ja, set</b> "
                    "markerer den som set i Silo og her. Krydset betyder, at du ikke "
                    "bliver spurgt igen.",
                ),
                (
                    "Hvad sker der, når mit ønske bliver opfyldt?",
                    "Silo giver dig besked, og titlen lægges på din <b>Planlagt</b> "
                    "(og dermed på din huskeliste i Silo), så du finder den igen. "
                    "Titler du allerede har set eller fjernet, bliver ikke lagt på "
                    "igen.",
                ),
                (
                    "Hvad er Hyggerens rækker i Silo?",
                    "Rækker på din Silo-startskærm, som TrackHyggeren fylder: <b>Til "
                    "dig</b> (nyt udvalg hver time), <b>Fordi du så …</b> (ud fra dine stjerner), <b>Dine venner "
                    "anbefaler</b>, en række til årstiden (jul i december, gys i "
                    "oktober, familiefilm resten af året) og <b>Bedst på Hyggeren</b>. "
                    "Fjerner du en række i Silo, bliver den væk. Du kan slå dem fra "
                    'under <a href="/kom-i-gang">Kom i gang</a>. Det kræver, at '
                    "TrackHyggeren kender din Silo-adgangskode (du er logget ind med "
                    "den).",
                ),
                (
                    "Hvorfor skifter rækkerne i Silo plads?",
                    "Hver gang Hyggerens rækker opdateres (hver time), får rækkerne "
                    "på din startskærm og dine film- og seriesider en ny rækkefølge, "
                    "lidt som på en streamingtjeneste: <b>Fortsæt med at se</b> og "
                    "<b>Til dig</b> øverst, og derefter skiftes personlige rækker, det "
                    "andre ser, danske titler, nyheder og temaer, så de samme slags "
                    "rækker ikke ligger i klump. Tidspunktet tæller også: <b>Date "
                    "night</b> rykker op fredag og lørdag aften, korte film om "
                    "morgenen og familiefilm i weekenden, og temarækkerne længere "
                    "nede skifter hver dag. Flytter du selv rundt på rækkerne i Silo, "
                    "beholder du din egen rækkefølge, indtil du nulstiller "
                    "startskærmen.",
                ),
                (
                    "Hvad er “Til dig”, “Film til dig” og “Serier til dig”?",
                    "Rækker i Silo med forslag kun til dig: <b>Til dig</b> på "
                    "startskærmen og <b>Film til dig</b> og <b>Serier til dig</b> "
                    "øverst på dine film- og seriesider. De får et nyt udvalg hver "
                    "time ud fra det, du lige har set, og passer til tidspunktet: kortere og "
                    "lettere på en hverdagsaften, film i weekenden. Hvert "
                    "udvalg blander de bedste forslag med lidt tilfældighed og et par "
                    "gode titler lidt uden for det, du plejer at se. Der er højst to "
                    "titler fra samme instruktør, og fra en filmserie får du den "
                    "første del, du ikke har set. Det du allerede har set eller "
                    "markeret <b>Ikke interesseret</b>, kommer ikke med. Rækkerne "
                    "virker også, hvis du kun bruger Silo, for TrackHyggeren læser "
                    "det du ser og dine favoritter dér.",
                ),
                (
                    "Hvor kommer forslagene fra?",
                    (
                        "Fra det du ser og giver hjerter, sammenholdt med hvad andre "
                        "ser: TMDB's anbefalinger, Trakt's relaterede titler og "
                        "bedømmelser, og MovieLens 32M, hvor 200.000 mennesker har "
                        "bedømt film. MovieLens slutter i 2023; nyere film placeres "
                        "ud fra deres TMDB- og Trakt-forbindelser. MovieLens-data: "
                        "F. Maxwell Harper og Joseph A. Konstan, 2015, The MovieLens "
                        "Datasets: History and Context, ACM TiiS 5(4), GroupLens, "
                        "University of Minnesota."
                    ),
                ),
                (
                    "Kan mine lister ses i Silo?",
                    "Ja. Åbn en af dine lister og tryk <b>Vis i Silo</b>. Listen bliver "
                    "en samling i Silo, og ændringer begge steder følges ad: tilføjer "
                    "eller fjerner du en titel det ene sted, sker det samme det andet "
                    "sted. Kun titler, der findes i Silo, kommer med.",
                ),
                (
                    "Hvad er “Vælg titler du kan lide”?",
                    'På <a href="/opdag/smag">Din smag</a> trykker du på titler fra '
                    "Silo, du har set og kunne lide. Fem er nok til, at forslagene på "
                    "Opdag, forsiden og i Silo passer til dig fra første dag. Du kan "
                    "altid rette dine valg.",
                ),
            ],
        },
        {
            "id": "venner",
            "title": "Venner",
            "items": [
                (
                    "Hvordan bliver jeg venner med nogen?",
                    f'Åbn <a href="{reverse("friends")}">Venner</a> i menuen, og søg '
                    "efter deres brugernavn under <b>Find en ven</b>. Tryk "
                    "<b>Tilføj som ven</b>. De får besked (på mail og som "
                    "notifikation, hvis de har slået det til) og kan sige ja eller "
                    "nej tak under Venner eller på forsiden. Har I begge spurgt, "
                    "bliver I venner med det samme. Siger de nej tak, får du "
                    "ingen besked.",
                ),
                (
                    "Hvad kan mine venner se?",
                    "Hvad du ser lige nu, har set for nylig, vil se, dine "
                    "karakterer, dine mærker og dine lister. Under Venner kan du "
                    "slå <b>Vis min aktivitet for mine venner</b> fra. Så ser dine "
                    "venner kun de lister, I har sammen. Folk, du ikke er venner "
                    "med, kan kun finde dit brugernavn.",
                ),
                (
                    "Hvad er der på en vens side?",
                    "Tryk på en ven under Venner. Du ser, hvor mange film, serier "
                    "og afsnit de har set, hvor ens jeres smag er (ud fra titler, I "
                    "begge har givet karakter), deres mærker, hvad de senest har "
                    "set og ser lige nu, deres højeste karakterer, og <b>I vil "
                    "begge se</b>: titler, I begge har på Planlagt. Deres lister "
                    "kan du kigge i, men ikke ændre.",
                ),
                (
                    "Hvordan laver vi en liste sammen?",
                    "På en vens side under <b>Lister</b>: skriv et navn, og tryk "
                    "<b>Lav listen</b>. I kan begge tilføje og fjerne titler. "
                    "Lister, I har sammen, står øverst med en grøn kant.",
                ),
                (
                    "Hvordan anbefaler jeg en titel til en ven?",
                    "Åbn titlens side. I boksen <b>Dine venner</b> trykker du "
                    "<b>Anbefal til en ven</b>, vælger en eller flere venner og "
                    "skriver evt. et par ord med. Den dukker op på deres forside "
                    "under Anbefalet af dine venner.",
                ),
                (
                    "Hvad viser boksen “Dine venner” på en titelside?",
                    "Hvilke af dine venner der har set titlen, er i gang med den "
                    "eller vil se den, og hvilken karakter de gav. Kun venner, der "
                    "viser deres aktivitet, er med.",
                ),
                (
                    "Hvordan fjerner jeg en ven?",
                    "Åbn vennens side, og tryk <b>Fjern som ven</b>. Lister, I "
                    "har lavet sammen, bliver ved med at være der.",
                ),
            ],
        },
        {
            "id": "beskeder-og-sprog",
            "title": "Notifikationer, mail og sprog",
            "items": [
                (
                    "Kan jeg få notifikationer på telefonen?",
                    "Ja. Under <b>Indstillinger › Notifikationer</b> trykker du "
                    "<b>Slå til på denne enhed</b> og vælger, hvad du vil have "
                    "besked om: nye afsnit af det, du følger, beskeder fra Hyggeren "
                    "(fx når dit ønske er klar) og venner (anmodninger og "
                    "anbefalinger). På iPhone og iPad skal TrackHyggeren først "
                    "lægges på hjemmeskærmen (Del → Føj til hjemmeskærm) og åbnes "
                    "derfra. <b>Send en test</b> viser, om det virker.",
                ),
                (
                    "Hvad er “Ugens overblik”?",
                    "En mail hver mandag med det, du så i ugen (film, afsnit og "
                    "cirka timer), nyt på Hyggeren valgt til dig, det populære på "
                    "Hyggeren, hvad dine venner så og anbefalede til dig, og et "
                    "lille tip. I december og januar er der et link "
                    "til dit Hyggeren Wrapped. Du slår den fra under "
                    "<b>Indstillinger › Notifikationer</b> eller med linket "
                    "nederst i mailen.",
                ),
                (
                    "Hvor skriver jeg min e-mail?",
                    "Under <b>Indstillinger › Konto</b>. Den bruges kun til Ugens "
                    "overblik, venneanmodninger og vigtige beskeder om din konto, "
                    "fx hvis din Silo-forbindelse mangler rettigheder.",
                ),
                (
                    "Kan TrackHyggeren være på engelsk?",
                    "Ja. Som udgangspunkt følger sproget din browser: dansk, hvis "
                    "browseren er sat til dansk, ellers engelsk. Under "
                    "<b>Indstillinger › Præferencer › Sprog</b> kan du vælge dansk "
                    "eller engelsk fast. Mails og notifikationer kommer på samme "
                    "sprog, og rækkerne på din Silo-startskærm får navne på dit "
                    "sprog. Skifter du sprog, tilbyder Præferencer at opdatere "
                    "rækkerne med det samme. Titler og "
                    "beskrivelser kommer fra filmdatabasen og "
                    "kan stadig være på dansk.",
                ),
            ],
        },
        {
            "id": "oensker",
            "title": "Ønsker og beskeder",
            "items": [
                (
                    "Hvordan ønsker jeg en film eller serie, Hyggeren ikke har?",
                    "Søg titlen frem med søgefeltet øverst, og åbn dens side. I "
                    "boksen <b>I Silo</b> står <b>Ønsk denne titel</b>, når den kan "
                    "ønskes. Den bliver så hentet til Hyggeren, og du får besked, "
                    "når den er klar.",
                ),
                (
                    "Hvor ser jeg mine ønsker?",
                    "Under <b>Dine ønsker</b> i menuen: alle titler, din konto har "
                    "ønsket, og hvordan det går (venter, godkendt, hentes, "
                    "tilgængelig). Er en titel klar, kan du åbne den i Silo derfra.",
                ),
                (
                    "Hvad er “Beskeder”?",
                    "Dine beskeder fra Silo: nye afsnit af serier, du følger, og "
                    "besked, når dine ønsker er klar. Tallet ved Beskeder i menuen "
                    "er antallet af ulæste.",
                ),
                (
                    "Der står, at min Silo-nøgle ikke må lave ønsker eller læse beskeder?",
                    "Log ud og ind igen på TrackHyggeren med din Silo-adgangskode. "
                    "Så laver TrackHyggeren automatisk en ny nøgle med de "
                    "rettigheder, og den gamle slettes.",
                ),
            ],
        },
        {
            "id": "statistik",
            "title": "Statistik og Hyggeren Wrapped",
            "items": [
                (
                    "Hvad er Hyggeren Wrapped?",
                    f'<a href="{reverse("wrapped")}">Hyggeren Wrapped</a> er dit år '
                    "foran skærmen: timer, film, afsnit, din længste stime, dine "
                    "serier og film, året måned for måned, største binge, "
                    "yndlingsgenrer, hvor meget dansk du har set, og hvordan du "
                    "ligger i forhold til resten af Hyggeren. Nederst er et kort, "
                    "du kan tage et skærmbillede af og dele. Timerne er et skøn ud "
                    "fra titlernes længde.",
                ),
                (
                    "Hvad er nyt på Statistik?",
                    "Øverst kan du se, hvornår på døgnet du ser mest, denne måned "
                    "mod sidste måned, hvor mange dage i træk du har set noget, og "
                    "hvor mange serier du har set færdig i år.",
                ),
            ],
        },
        {
            "id": "aendringer",
            "title": "Hvad er anderledes end Yamtrack?",
            "items": [
                (
                    "Hvad er tilpasset til Hyggeren?",
                    "<ul>"
                    "<li>Navn, logo og ikon er TrackHyggeren, og alt er på dansk (eller engelsk, se ovenfor).</li>"
                    "<li>Silo er den eneste integration under Integrationer. "
                    "Engangsimport fra fx Trakt ligger stadig under "
                    "Indstillinger → Importér data.</li>"
                    "<li>Konti oprettes med en Silo-nøgle, og der er en guide til "
                    "at komme i gang.</li>"
                    "<li>Nyt: Afspiller nu, Fortsæt i Silo, Nye afsnit klar til dig, "
                    "Hvad syntes du?, Populært på Hyggeren, I Silo-boksen på "
                    "titelsider, ønsker, beskeder, Hyggeren Wrapped, Kom i gang, "
                    "Senest registreret, umatchede titler og synkronisering af "
                    "bedømmelser og huskeliste.</li>"
                    "<li>Også nyt: venner, anbefalinger og fælles lister, Nyt på "
                    "Hyggeren til dig, milepæle og mærker, Står stille, "
                    "notifikationer på telefonen, Ugens overblik på mail og "
                    "engelsk efter browserens sprog.</li>"
                    "<li>På telefonen er der en menulinje i bunden af skærmen.</li>"
                    "<li>Skjult: manga, tegneserier, spil og brætspil, “Opret "
                    "egen”, Kalender, Om og Avanceret.</li>"
                    "</ul>",
                ),
            ],
        },
    ]


def _add_admin(user, faq):
    """Staff get the admin section (Danish only)."""
    try:
        admin = reverse("admin:index")
    except NoReverseMatch:  # The admin is switched off on this server
        admin = None
    if user.is_staff and admin:
        faq.append(
            {
                "id": "admin",
                "title": "For administratorer",
                "admin": True,
                "items": [
                    (
                        "Hvordan kommer jeg ind i admin?",
                        f'Gå til <a href="{admin}">{admin}</a>. Kun brugere, der '
                        "står i serverindstillingen <code>ADMIN_USERNAMES</code>, "
                        "får adgang. Øverst i admin står TrackHyggerens egne "
                        "sider, og under dem Django's almindelige admin.",
                    ),
                    (
                        "Visningsstatistik",
                        "Under <b>Drift › Statistik</b>: overblik over hele serveren: film, afsnit og anime set i "
                        "dag og i alt, en tabel pr. bruger med Silo-profil, "
                        "seneste visning og seneste login, et søjlediagram over "
                        "visninger pr. dag (hold musen over en søjle for tallene) "
                        "og de mest sete film og serier. Siden ændrer ingenting.",
                    ),
                    (
                        "Ser nu",
                        "Under <b>Drift › Ser nu</b>: hvad hver forbundet bruger ser i Silo lige nu (afspiller "
                        "eller på pause, og hvor langt de er), og deres "
                        "synkronisering: broens tilstand, hvornår der sidst blev "
                        "synkroniseret, og eventuelle fejl. Siden opdaterer sig "
                        "selv hvert 15. sekund.",
                    ),
                    (
                        "Systemhelbred",
                        "Under <b>Drift › Systemhelbred</b>: baggrundsjob, der kører og venter (fx importer, og for "
                        "hvilken bruger), job der er fejlet, om broen svarer, "
                        "hukommelse for serveren og TrackHyggeren selv, og "
                        "brugere med synkroniseringsfejl eller umatchede titler. "
                        "<b>Silo-nøgler</b> viser for hver forbundet bruger, om "
                        "deres Silo-nøgle virker, mangler rettigheder (fx til "
                        "ønsker og beskeder) eller er afvist af Silo, plus seneste "
                        "synkronisering og import. Nøglerne tjekkes hver 6. time, "
                        "eller med det samme via <b>Tjek alle nøgler nu</b>. En "
                        "afvist nøgle løses med <b>Nulstil Silo-opsætning</b> under Brugere › Konti, "
                        "eller ved at brugeren logger ind med sin Silo-adgangskode. "
                        "<b>Backup</b> viser, hvornår den seneste natlige backup "
                        "blev hentet, og bliver rød efter 36 timer uden. "
                        "Siden opdaterer sig selv hvert 30. sekund. Baggrunds"
                        "arbejderen kører op til tre job ad gangen.",
                    ),
                    (
                        "Ny bruger: velkomstlinks",
                        "Under <b>Brugere › Opret bruger</b> skriver du brugerens e-mail og vælger "
                        "en gruppe og et sprog (dansk, engelsk eller automatisk efter "
                        "browseren; velkomstmailen og Silo-rækkerne følger det). "
                        "TrackHyggeren opretter brugeren i Silo med en "
                        "tilfældig adgangskode, sætter dem i gruppen (som bestemmer "
                        "deres biblioteker), laver deres API-nøgle og deres "
                        "TrackHyggeren-konto med samme login og sætter "
                        "Silo-startskærmen op. Silo vælger brugernavnet. Du får "
                        "brugernavn, adgangskode og et velkomstlink, der virker i 7 "
                        "dage, med deres login, app-guide og links til Silos "
                        "indstillinger. Skriv flere e-mails (én pr. linje) for at "
                        "oprette flere på én gang. Har brugeren allerede en "
                        "Silo-konto, bruger du <b>Har brugeren allerede en Silo-konto?</b> og "
                        "skriver deres login; har de en TrackHyggeren-konto, bliver "
                        "den genkendt og blot forbundet. Adgangskoden på "
                        "velkomstsiden gemmes krypteret og slettes, når linket "
                        "udløber. Under <b>Brugere › Velkomstlinks</b> kan du tilbagekalde et link når som helst. Du kan "
                        "kopiere en færdig besked med linket, forlænge et link 7 dage "
                        "og se, om brugeren har åbnet linket, logget ind og set "
                        "noget. Brugerne kan logge ind på TrackHyggeren med deres "
                        "Silo-adgangskode, også efter de har skiftet den i Silo.",
                    ),
                    (
                        "Mails",
                        f"TrackHyggeren sender mails fra {parseaddr(settings.MAIL_FROM)[1]}: "
                        "velkomstlinket, når du opretter en bruger; et nyt link, når "
                        "du giver en bruger en ny adgangskode; højst tre påmindelser "
                        "(en måned imellem), hvis brugerens Silo-forbindelse mangler "
                        "rettigheder; og <b>Ugens overblik</b> hver mandag, med "
                        "Hyggeren Wrapped i december og januar. Under <b>Brugere › "
                        "Mails</b> ser du hver mail, og om den blev leveret eller "
                        "afvist. Under <b>Brugere › Konti</b> åbner du en bruger for "
                        "at rette e-mailadressen eller <b>nulstille adgangskoden</b>: "
                        "skift den først i Silo, skriv den samme der, så tager "
                        "TrackHyggeren den i brug og sender et nyt velkomstlink. "
                        "Brugerne kan selv skrive deres e-mail under Indstillinger.",
                    ),
                    (
                        "Velkomstmail til en eksisterende bruger",
                        "Under <b>Brugere › Konti</b> har aktive brugere, der aldrig har "
                        "fået en velkomstmail, mærket <b>Ingen velkomstmail</b>, og "
                        "filteret af samme navn viser kun dem. Vælg <b>Send "
                        "velkomstmail</b> i brugerens menu, eller åbn brugeren og brug "
                        "boksen <b>Velkomstmail</b>. Det laver et nyt velkomstlink "
                        "(gyldigt i 7 dage, med brugerens gemte Silo-login, hvis der er "
                        "et) og sender det. Et tidligere link holder op med at virke. "
                        "Du kan også vælge brugerens sprog der. "
                        "Har brugeren ingen e-mail, hedder knappen <b>Lav "
                        "velkomstlink</b>: linket og en færdig besked står så i boksen "
                        "med knapper til at kopiere dem.",
                    ),
                    (
                        "Silo-administratorlogin",
                        "Under <b>Silo › Forbindelse</b> gemmer en Silo-administrator sit "
                        "login én gang. TrackHyggeren bruger det til at oprette "
                        "brugere og styre grupper, så alle TrackHyggeren-"
                        "administratorer kan gøre det uden selv at være "
                        "Silo-administrator. Loginnet testes, før det gemmes. "
                        "Adgangskoden gemmes krypteret med en nøgle, der kun findes "
                        "på serveren (ikke i databasen eller dens backups), og den "
                        "vises aldrig; den kan kun testes, erstattes eller fjernes. "
                        "Skifter administratoren sin Silo-adgangskode, skal loginnet "
                        "gemmes igen.",
                    ),
                    (
                        "Silo-grupper",
                        "Under <b>Silo › Grupper</b>: grupperne bestemmer, hvilke biblioteker brugerne kan se i "
                        "Silo, og hver husstandsprofil hører til én gruppe. Her kan "
                        "du oprette, omdøbe og slette grupper, vælge deres "
                        "biblioteker (eller alle, også nye) under <b>Redigér gruppen</b>, "
                        "og åbne <b>Medlemmer</b>: sæt flueben ved en eller flere "
                        "profiler og tryk <b>Flyt valgte</b> for at flytte dem til en "
                        "anden gruppe, eller tilføj en profil fra en anden gruppe. "
                        "<b>+ Ny gruppe</b> står nederst. Kun aktive biblioteker vises. "
                        "Ændringer sker med det samme i Silo. "
                        "Ved hvert medlem er <b>Egne biblioteker</b>: her "
                        "vælger du biblioteker for netop den person (alle deres "
                        "profiler). Personen får en gruppe for sig selv i Silo "
                        "(«Personlig: navn», vist under Egne biblioteker), og "
                        "<b>Følg gruppen igen</b> flytter dem tilbage til deres "
                        "gruppe og sletter den.",
                    ),
                    (
                        "Silo-startskærm",
                        "Under <b>Silo › Startskærm</b>: Hyggerens standardopsætning af Silo: rækkerne på "
                        "startskærmen og bibliotekssiderne (Dansk, det andre ser "
                        "lige nu, nye sæsoner, samlinger, stemninger og meget mere, "
                        "uden Senest tilføjet) og plakat-badges med opløsning, sprog "
                        "og bedømmelse. Nye velkomstlinks får den automatisk. Du kan "
                        "anvende den på én bruger (med en gemt eller indtastet "
                        "adgangskode) eller på alle med et aktivt velkomstlink; det "
                        "sker i baggrunden, og resultatet står på siden. Opsætningen "
                        "kan redigeres som JSON, og samlinger og badges kan kopieres "
                        "fra en Silo-profil. Når den anvendes, fornyes brugerens "
                        "Silo-nøgle også, hvis den mangler rettigheder.",
                    ),
                    (
                        "Brugere",
                        "Under <b>Brugere › Konti</b>: alle brugere med en søgning og en handlingsmenu pr. bruger: "
                        "<ul><li><b>Deaktivér</b> / <b>Genaktivér</b>: brugeren kan "
                        "ikke logge ind, indtil du genaktiverer. Intet bliver "
                        "slettet.</li>"
                        "<li><b>Afbryd Silo</b>: fjerner brugerens Silo-nøgle, så "
                        "synkroniseringen stopper. Brugeren kan forbinde igen med "
                        "en ny nøgle.</li>"
                        "<li><b>Importér fra Silo</b>: henter brugerens hele "
                        "Silo-historik, ligesom knappen under Integrationer.</li>"
                        "<li><b>Nulstil Silo-opsætning</b>: giver brugeren "
                        "Silo-startskærmen igen (kræver en gemt adgangskode fra et "
                        "aktivt velkomstlink).</li>"
                        "<li><b>Tjek Silo</b>: viser, hvad Silo har af brugerens "
                        "historik (færdige og igangværende titler, historik og hvor "
                        "den kom fra), så du kan se, om der er noget at importere.</li>"
                        "</ul>",
                    ),
                    (
                        "Hvad bør jeg vide om driften?",
                        "<ul>"
                        "<li>TrackHyggeren genstarter, når en ny version udrulles "
                        "eller serverindstillinger ændres. Det tager omkring et "
                        "minut, og importer, der kører, bliver afbrudt.</li>"
                        "<li>Broen kører som sin egen tjeneste. Svarer den ikke, "
                        "står det på Systemhelbred og Ser nu, og visninger bliver "
                        "stadig hentet ved kvartersgennemgangen.</li>"
                        "<li>Hver nat tages en sikkerhedskopi af TrackHyggerens "
                        "database, som gemmes i mappen <b>TrackHyggeren backups</b> "
                        "på administratorens Google Drive; de 14 nyeste beholdes. "
                        "Kopien hentes fra <code>/api/v1/backup/</code>, som kun "
                        "administratorer kan bruge med deres API-token.</li>"
                        "<li>Der kører kun én Silo-import eller -eksport ad "
                        "gangen pr. bruger.</li>"
                        "<li>Tunge opgaver (Silo-startskærm for mange brugere, "
                        "importer og kalenderen) kører i baggrunden, så siden ikke "
                        "går i stå. Admin-siderne virker også på telefonen.</li>"
                        "</ul>",
                    ),
                ],
            },
        )
