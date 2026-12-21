"""The FAQ in English, for users whose browser or settings ask for English.

The same questions as app/faq.py (the Danish original); keep the two in step.
The admin section is only in Danish.
"""

from django.conf import settings
from django.urls import reverse

SILO = settings.SILO_URL


def sections(integrations, latest, wrapped):
    """Return the users' FAQ sections in English."""
    return [
        {
            "id": "kom-i-gang",
            "title": "Getting started",
            "items": [
                (
                    "What is TrackHyggeren?",
                    "TrackHyggeren is your personal diary of everything you watch on "
                    f'<a href="{SILO}" target="_blank" rel="noopener">Hyggeren</a> '
                    "(Silo). Every film and every episode you finish is recorded "
                    "automatically, so you can see your history, statistics, "
                    "ratings and what you plan to watch. TrackHyggeren is built "
                    "on the open project Yamtrack and adapted for Silo.",
                ),
                (
                    "How do I create an account?",
                    "Only Silo users can sign up. On the login page, choose "
                    "<b>Create an account with your Silo key</b>. You make an API "
                    "key in Silo (Settings → API keys) and tick the three "
                    "permissions under <b>Access</b>:"
                    "<ul><li>“Browse what the profile can see…”</li>"
                    "<li>“Read the profile's watch history…”</li>"
                    "<li>“Mark titles watched or unwatched…”</li></ul>"
                    "Paste the key (it starts with <code>sa_</code>), choose a "
                    "username and password, and then pick your Silo profile. "
                    "Ordinary sign-up without a Silo key is turned off.",
                ),
                (
                    "What happens right after I connect Silo?",
                    "Home shows a short guide until the connection is in place. "
                    "Then TrackHyggeren starts following what you watch from now "
                    "on. If you also want your earlier history, press "
                    f'<b>Import history from Silo</b> under <a href="{integrations}">'
                    "Settings → Integrations</a>.",
                ),
                (
                    "Can I log in with my Silo password?",
                    "Yes. TrackHyggeren asks Silo when you log in. If you have "
                    "changed your password in Silo, the new one works here straight "
                    "away, and TrackHyggeren remembers it. At the same time your "
                    "Silo key is renewed if it has stopped working.",
                ),
                (
                    "Can others in my household get their own TrackHyggeren account?",
                    "Yes, if they have their own profile on your Silo account. On "
                    "the <b>Getting started</b> page, press <b>Add my household's "
                    "profiles</b> and enter your Silo password. Each profile gets an "
                    "account with the profile's name and the same password as "
                    "yours. Profiles with a PIN are skipped.",
                ),
                (
                    "What is the “Getting started” page?",
                    "Links to the Silo app and the Jellyfin app, your own Jellyfin "
                    "details and Silo's settings. At the bottom you can reset your "
                    "Silo start screen to Hyggeren's: rows in a good order, the "
                    "same on the library pages, and posters with resolution, "
                    "language and rating.",
                ),
                (
                    "Which media types can I follow?",
                    "Films, series, anime and books. Manga, comics, games and board "
                    "games are hidden, because they are not in Silo.",
                ),
            ],
        },
        {
            "id": "synkronisering",
            "title": "Syncing with Silo",
            "items": [
                (
                    "How does what I watch in Silo get into TrackHyggeren?",
                    "A small service, <b>the bridge</b>, runs next to "
                    "TrackHyggeren. Every minute it asks TrackHyggeren to fetch "
                    "your latest views from Silo. So when Silo marks a film or an "
                    "episode as watched, it shows up in TrackHyggeren within about "
                    "a minute. Every 15 minutes TrackHyggeren also does an extra "
                    "pass, which catches anything that slipped through and "
                    "updates ratings and the watchlist.",
                ),
                (
                    "What about things I have started but not finished?",
                    "A film you have started in Silo shows as <b>In progress</b> "
                    "here, and when you finish it, it is marked as watched. If you "
                    "start an episode of a series, the series shows as <b>In "
                    "progress</b>, but the episode only counts as watched once you "
                    "have finished it. A film or series you have already finished "
                    "is not set back to In progress just because you start it again.",
                ),
                (
                    "What happens when I rewatch something?",
                    "A rewatch is recorded as a new rewatch with its own date, so "
                    "your history shows every time you watched it. If Silo marks "
                    "the same title as watched several times within 15 minutes, it "
                    "only counts as one view.",
                ),
                (
                    "What does “Import history from Silo” do?",
                    "It fetches your whole watch history from Silo in one go. "
                    "Titles you have already recorded are not recorded again. A "
                    "progress bar shows how far the import has come. A large "
                    "history can take a while, and you can use TrackHyggeren in "
                    "the meantime. Only one import runs at a time per user.",
                ),
                (
                    "What does “Import history to Silo” do?",
                    "It goes the other way: everything you have watched in "
                    "TrackHyggeren (for example from a Trakt import) is marked as "
                    "watched in Silo. It only works for titles in Silo's library. "
                    "Titles already marked as watched in Silo are left alone.",
                ),
                (
                    "Are my ratings synced?",
                    "Yes, both ways, when <b>Sync ratings</b> is on. If you rate a "
                    "film or series in Silo (1–10), it gets the same rating here, "
                    "and if you rate it here, the rating is sent to Silo. If you "
                    "remove a rating here, it is removed in Silo too.",
                ),
                (
                    "How does Silo's watchlist fit with Planned?",
                    "When <b>Sync watchlist</b> is on, films and series on your "
                    "Silo watchlist are put in <b>Planned</b> here, if you don't "
                    "already follow them. A series you are already watching or "
                    "have watched is not changed. If you set something to Planned "
                    "here yourself, it goes on your Silo watchlist. Turn the "
                    "setting off if you want to keep the two apart.",
                ),
                (
                    "What do the settings for “Mark as watched” and “Mark as unwatched” do?",
                    "If you mark something as watched in Silo yourself (a film, an "
                    "episode, a season or a whole series), it is marked here too. "
                    "“Mark as unwatched” removes your latest view here when you "
                    "mark something as unwatched in Silo. So it can delete history, "
                    "which is why you can turn it off.",
                ),
                (
                    "What are “Unmatched titles”?",
                    "Titles from Silo that TrackHyggeren could not find on TMDB "
                    "(the film database TrackHyggeren gets titles and posters "
                    "from), or that are no longer in Silo. They are listed under "
                    "Integrations with an explanation. Press <b>Try again</b> once "
                    "the title has been fixed in Silo.",
                ),
                (
                    "Why do new seasons show up in Planned?",
                    "When a series you have finished gets a new season, the series "
                    "is opened again and the new season is put in Planned, so you "
                    "don't miss it. This only happens for seasons after the last "
                    "one you follow. Seasons you skipped in the middle of a series "
                    "are not added.",
                ),
                (
                    "What if Silo no longer accepts my key?",
                    "Then there is a message under Integrations, and syncing "
                    "pauses. Make a new key in Silo and connect again. Your history "
                    "in TrackHyggeren stays.",
                ),
                (
                    "What happens if I disconnect?",
                    "TrackHyggeren stops fetching from and sending to Silo. "
                    "Everything you have already recorded stays, and you can "
                    "connect again at any time.",
                ),
            ],
        },
        {
            "id": "forsiden",
            "title": "Home and title pages",
            "items": [
                (
                    "What is “Now playing” at the top of Home?",
                    "What you are watching in Silo right now, with the poster and "
                    "how far you are. It updates every 15 seconds. If playback "
                    "stands still for about 45 seconds, it shows as <b>Paused</b>, "
                    "also when you have paused but still have the Silo app open. "
                    "After standing still for an hour, it disappears from Home.",
                ),
                (
                    "What is “Continue in Silo”?",
                    "The same Continue row you have in Silo: films and episodes "
                    "you are halfway through, and the next episode of series you "
                    "are watching. The first is shown as a big card with a picture "
                    "and a <b>Continue</b> button, the rest as a row of posters. "
                    "Tap a card to continue in Silo.",
                ),
                (
                    "What is “New episodes ready for you”?",
                    "Series you have watched in the last few months where Silo "
                    "already has the next episode you haven't seen. The card shows "
                    "how many new episodes are waiting, and plays the next one "
                    "straight in Silo.",
                ),
                (
                    "What is “Upcoming episodes”?",
                    "Episodes of series you follow that come out within the next "
                    "three weeks, with the day (Today, Tomorrow, weekday or date). "
                    "Tap the card to open the series.",
                ),
                (
                    "What is “What did you think?”",
                    "Films and series you finished in the last few days and haven't "
                    "rated. Tap a number from 1 to 10, and the rating is saved here "
                    "and in Silo, where it makes the recommendations better. "
                    "<b>Skip</b> removes the question.",
                ),
                (
                    "What is “Popular on Hyggeren this week”?",
                    "The titles most TrackHyggeren users have watched in the last 7 "
                    "days. It only says how many have watched them, never who.",
                ),
                (
                    "What is “Because you watched …”?",
                    "Suggestions based on two of your recent favourites: titles you "
                    "rated highly or watched recently. Only titles Silo has, and "
                    "that you don't already have in TrackHyggeren, are shown. The "
                    "first time, the row takes a moment to appear, and after that "
                    "it is updated a few times a day.",
                ),
                (
                    "What is “New on Hyggeren for you”?",
                    "Titles Hyggeren added recently, picked from the genres you "
                    "usually watch. Only titles from the libraries you can see in "
                    "Silo are shown, and nothing you have already watched or have "
                    "in TrackHyggeren.",
                ),
                (
                    "What is “Recommended by your friends”?",
                    "Titles your friends recommended to you, with their note if "
                    "they wrote one. Tap the cross to take a recommendation off "
                    "Home.",
                ),
                (
                    "What is “Your friends are watching”?",
                    "What your friends watched in the last two weeks, newest "
                    "first, and who watched it. Only friends who show their "
                    "activity are included.",
                ),
                (
                    "What is a “Milestone”?",
                    "A card that shows up on Home when you reach, say, 50 films, "
                    "1,000 episodes, 10 finished series or 30 days in a row with "
                    "something watched. Close it with the cross. Your milestones "
                    "also show as <b>Badges</b> on your page for your friends.",
                ),
                (
                    "What is “Stalled”?",
                    "Series you are marked as watching but haven't watched for "
                    "over three months. Choose <b>Continue</b> to open the series, "
                    "<b>Pause</b>, <b>Drop</b> or <b>Not now</b>. Continue and Not "
                    "now keep the series off the card for two months. Tidying up "
                    "makes your suggestions and statistics fit better.",
                ),
                (
                    "Where did “In progress” go?",
                    "Home now only shows <b>Planned</b>. What you are watching is "
                    "under each type in the menu (for example Series and Films) and "
                    "in Continue in Silo.",
                ),
                (
                    "What does the “In Silo” box on a title page show?",
                    "If Silo has the title, it says what Silo has: 4K, HDR, Danish "
                    "audio and Danish subtitles, plus audio and subtitle languages. "
                    "On a series it says how far you have got, with a button for the "
                    "next episode. If Silo doesn't have it, you can request it (see "
                    "below).",
                ),
                (
                    "What does “Open in Silo” on a title page do?",
                    "It opens the film or series in Silo. The button is only there "
                    "when the title is in Silo's library.",
                ),
                (
                    "What does “Latest tracked” show?",
                    f'<a href="{latest}">Latest tracked</a> in the menu shows the '
                    "films and episodes you watched most recently, newest first, "
                    "with the time you watched them. It is the quickest place to "
                    "check that something from Silo has come through.",
                ),
            ],
        },
        {
            "id": "opdag",
            "title": "Discover and Silo",
            "items": [
                (
                    "What is Discover?",
                    '<a href="/opdag">Discover</a> shows everything in your Silo sorted '
                    "by your taste. Each poster has a number (how well it suits you), "
                    "a play button that opens the title in Silo, and buttons for "
                    "<b>Planning</b> and <b>Not interested</b>. Below the filters are "
                    "rows with your taste, people you follow, film series you are part "
                    "way through, your friends' favourites, Hyggeren's top list and "
                    "hidden gems.",
                ),
                (
                    "How is the percentage worked out?",
                    "From your ratings and what you watched. TrackHyggeren knows "
                    "every title in Silo by director, writer, cast, topics, genre, "
                    "language, country and decade, and rare things (a particular "
                    "director) weigh more than common ones (drama). What you rated "
                    "high, made a favourite in Silo or watched recently pulls up; "
                    "what you rated low, dropped or marked <b>Not interested</b> "
                    "pulls down. The title's own rating, your friends' ratings and "
                    "what people with taste like yours enjoyed count too. The more "
                    "titles you rate, the better the number fits.",
                ),
                (
                    "What does “Because you liked …” on a poster mean?",
                    "The title you watched that the suggestion is most like, for "
                    "example the same director, the same cast or the same topic. It "
                    "is only shown on suggestions that suit you well.",
                ),
                (
                    "Can I filter and combine?",
                    "Yes. Pick films or series, genre, decade, length, language and "
                    "country, or only what your friends watched. Filters combine, and "
                    "the address can be shared. <b>Can be requested</b> shows titles "
                    "that are not in Silo yet, with a <b>Request</b> button. "
                    "<b>Surprise me</b> gives one suggestion at a time with the "
                    "filters you chose.",
                ),
                (
                    "What does Not interested do?",
                    "The title leaves suggestions here and in Silo, including Silo's "
                    "own recommendations. You can undo it straight away on the card, "
                    "or later on the title's page. Titles you mark in Silo's apps are "
                    "hidden here too (every night).",
                ),
                (
                    "How do I follow a director or actor?",
                    "Tap a name on a title page, or search at the top of Discover. "
                    "Their page shows everything they made: what is in your Silo, "
                    "what you watched and what can be requested. Tap <b>Follow</b> to "
                    "be told (with a card on Home) when something new with them comes "
                    "to Silo.",
                ),
                (
                    "What is the film series box on title pages?",
                    "When a film belongs to a series (a trilogy, say), its page shows "
                    "all the films in order, which ones you watched, and a button for "
                    "the next. Discover shows the series you are part way through.",
                ),
                (
                    "What does \"Did you finish it?\" on Home mean?",
                    "When you stop a film in Silo just before the end (usually during "
                    "the credits), Home asks the next day. <b>Yes</b> marks it watched "
                    "in Silo and here. The cross means you will not be asked again.",
                ),
                (
                    "What happens when my request is filled?",
                    "Silo tells you, and the title is put on your <b>Planning</b> (and "
                    "so on your Silo watchlist), so you find it again. Titles you "
                    "already watched or removed are not added again.",
                ),
                (
                    "What are Hyggeren's rows in Silo?",
                    "Rows on your Silo start screen that TrackHyggeren fills: <b>For "
                    "you</b> (a new selection every hour), <b>Because you watched …</b> (from your ratings), <b>Your "
                    "friends recommend</b>, a seasonal row (Christmas in December, "
                    "horror in October, family films the rest of the year) and "
                    "<b>Best on Hyggeren</b>. Remove a row in Silo and it stays gone. "
                    'You can turn them off under <a href="/kom-i-gang">Getting '
                    "started</a>. TrackHyggeren needs to know your Silo password for "
                    "this (you signed in with it).",
                ),
                (
                    "Why do the rows in Silo change places?",
                    "Each time Hyggeren's rows are updated (every hour), the rows on your "
                    "start screen and your film and series pages get a new order, a bit like "
                    "a streaming service: <b>Continue watching</b> and <b>For you</b> at the "
                    "top, then personal rows, what others watch, Danish titles, new titles and "
                    "themes take turns, so rows of the same kind are not bunched together. The "
                    "time counts too: <b>Date night</b> moves up on Friday and Saturday "
                    "evenings, short films in the morning and family films at weekends, and "
                    "the themed rows further down change every day. If you move the rows "
                    "around in Silo yourself, you keep your own order until you reset the "
                    "start screen.",
                ),
                (
                    "What are “For you”, “Films for you” and “Series for you”?",
                    "Rows in Silo with suggestions just for you: <b>For you</b> on "
                    "the start screen, and <b>Films for you</b> and <b>Series for "
                    "you</b> at the top of your film and series pages. They get a new "
                    "selection every hour from what you just watched, and suit the time: "
                    "shorter and lighter on a weeknight, films at the weekend. Each selection mixes the best suggestions "
                    "with a little chance and a couple of good titles just outside "
                    "what you usually watch. There are at most two titles by the same "
                    "director, and from a film series you get the first part you have "
                    "not seen. What you have already watched or marked <b>Not "
                    "interested</b> is left out. The rows work even if you only use "
                    "Silo, because TrackHyggeren reads what you watch and your "
                    "favourites there.",
                ),
                (
                    "Where do the suggestions come from?",
                    "From what you watch and heart, set against what others watch: "
                    "TMDB's recommendations, Trakt's related titles and ratings, and "
                    "MovieLens 32M, where 200,000 people rated films. MovieLens ends "
                    "in 2023; newer films are placed by their TMDB and Trakt links. "
                    "MovieLens data: F. Maxwell Harper and Joseph A. Konstan, 2015, "
                    "The MovieLens Datasets: History and Context, ACM TiiS 5(4), "
                    "GroupLens, University of Minnesota.",
                ),
                (
                    "Can my lists be seen in Silo?",
                    "Yes. Open one of your lists and tap <b>Show in Silo</b>. The list "
                    "becomes a collection in Silo, and changes on either side follow: "
                    "add or remove a title in one place and the same happens in the "
                    "other. Only titles that are in Silo are included.",
                ),
                (
                    "What is \"Pick titles you like\"?",
                    'On <a href="/opdag/smag">Your taste</a> you tap titles from Silo '
                    "that you watched and liked. Five is enough for suggestions on "
                    "Discover, Home and in Silo to suit you from day one. You can "
                    "always change your picks.",
                ),
            ],
        },
        {
            "id": "venner",
            "title": "Friends",
            "items": [
                (
                    "How do I become friends with someone?",
                    f'Open <a href="{reverse("friends")}">Friends</a> in the menu '
                    "and search for their username under <b>Find a friend</b>. Tap "
                    "<b>Add as friend</b>. They are told (by mail, and as a "
                    "notification if they turned those on) and can tap Accept or "
                    "No thanks under Friends or on Home. If you both asked, you are "
                    "friends at once. If they say no thanks, you are not told.",
                ),
                (
                    "What can my friends see?",
                    "What you are watching now, have watched lately and want to "
                    "watch, your ratings, your badges and your lists. Under Friends "
                    "you can turn off <b>Show my activity to my friends</b>. Then "
                    "your friends only see the lists you share. People you are not "
                    "friends with can only find your username.",
                ),
                (
                    "What is on a friend's page?",
                    "Tap a friend under Friends. You see how many films, series "
                    "and episodes they have watched, how alike your taste is (from "
                    "titles you have both rated), their badges, what they watched "
                    "lately and are watching now, their highest ratings, and "
                    "<b>You both want to watch</b>: titles on both your Planned "
                    "lists. You can look at their lists but not change them.",
                ),
                (
                    "How do we make a list together?",
                    "On a friend's page under <b>Lists</b>: type a name and tap "
                    "<b>Make the list</b>. You can both add and remove titles. "
                    "Lists you share are at the top with a green edge.",
                ),
                (
                    "How do I recommend a title to a friend?",
                    "Open the title's page. In the <b>Your friends</b> box, tap "
                    "<b>Recommend to a friend</b>, pick one or more friends and "
                    "add a few words if you like. It shows up on their Home under "
                    "Recommended by your friends.",
                ),
                (
                    "What does the “Your friends” box on a title page show?",
                    "Which of your friends have watched the title, are watching it "
                    "or want to, and the rating they gave. Only friends who show "
                    "their activity are included.",
                ),
                (
                    "How do I remove a friend?",
                    "Open their page and tap <b>Remove friend</b>. Lists you made "
                    "together stay.",
                ),
            ],
        },
        {
            "id": "beskeder-og-sprog",
            "title": "Notifications, mail and language",
            "items": [
                (
                    "Can I get notifications on my phone?",
                    "Yes. Under <b>Settings › Notifications</b>, tap <b>Turn on "
                    "for this device</b> and pick what you want to hear about: new "
                    "episodes of what you follow, messages from Hyggeren (for "
                    "example when your request is ready) and friends (requests and "
                    "recommendations). On iPhone and iPad, first add TrackHyggeren "
                    "to the home screen (Share → Add to Home Screen) and open it "
                    "from there. <b>Send a test</b> shows whether it works.",
                ),
                (
                    "What is the “Weekly overview”?",
                    "A mail every Monday with what you watched that week (films, "
                    "episodes and roughly how many hours), new titles on Hyggeren "
                    "picked for you, what is popular on Hyggeren, what your friends "
                    "watched and recommended to you, and a small tip. "
                    "In December and January it links to your Hyggeren Wrapped. "
                    "Turn it off under <b>Settings › Notifications</b> or with the "
                    "link at the bottom of the mail.",
                ),
                (
                    "Where do I enter my email?",
                    "Under <b>Settings › Account</b>. It is only used for the "
                    "weekly overview, friend requests and important messages about "
                    "your account, such as your Silo connection missing "
                    "permissions.",
                ),
                (
                    "Can TrackHyggeren be in Danish?",
                    "Yes. By default the language follows your browser: Danish if "
                    "the browser is set to Danish, otherwise English. Under "
                    "<b>Settings › Preferences › Language</b> you can pick Danish "
                    "or English for good. Mails and notifications use the same "
                    "language, and the rows on your Silo start screen are named in "
                    "your language. If you change language, Preferences offers to "
                    "update the rows right away. Titles "
                    "and descriptions come from the film "
                    "database and may still be in Danish.",
                ),
            ],
        },
        {
            "id": "oensker",
            "title": "Requests and messages",
            "items": [
                (
                    "How do I request a film or series Hyggeren doesn't have?",
                    "Search for the title with the search box at the top, and open "
                    "its page. In the <b>In Silo</b> box it says <b>Request this "
                    "title</b> when it can be requested. It is then fetched to "
                    "Hyggeren, and you are told when it is ready.",
                ),
                (
                    "Where do I see my requests?",
                    "Under <b>Your requests</b> in the menu: every title your "
                    "account has requested, and how it is going (waiting, approved, "
                    "downloading, available). When a title is ready, you can open it "
                    "in Silo from there.",
                ),
                (
                    "What are “Messages”?",
                    "Your messages from Silo: new episodes of series you follow, and "
                    "a message when your requests are ready. The number next to "
                    "Messages in the menu is how many are unread.",
                ),
                (
                    "It says my Silo key may not make requests or read messages?",
                    "Log out and in again on TrackHyggeren with your Silo password. "
                    "TrackHyggeren then makes a new key with those permissions "
                    "automatically, and the old one is deleted.",
                ),
            ],
        },
        {
            "id": "statistik",
            "title": "Statistics and Hyggeren Wrapped",
            "items": [
                (
                    "What is Hyggeren Wrapped?",
                    f'<a href="{wrapped}">Hyggeren Wrapped</a> is your year in '
                    "front of the screen: hours, films, episodes, your longest "
                    "streak, your series and films, the year month by month, biggest "
                    "binge, favourite genres, how much Danish you watched, and how "
                    "you compare with the rest of Hyggeren. At the bottom is a card "
                    "you can screenshot and share. The hours are an estimate based "
                    "on the titles' length.",
                ),
                (
                    "What is new on Statistics?",
                    "At the top you can see what time of day you watch most, this "
                    "month against last month, how many days in a row you have "
                    "watched something, and how many series you have finished this "
                    "year.",
                ),
            ],
        },
        {
            "id": "aendringer",
            "title": "What is different from Yamtrack?",
            "items": [
                (
                    "What is adapted for Hyggeren?",
                    "<ul>"
                    "<li>Name, logo and icon are TrackHyggeren, and everything is in "
                    "Danish and English.</li>"
                    "<li>Silo is the only integration under Integrations. One-off "
                    "imports from, for example, Trakt are still under Settings → "
                    "Import data.</li>"
                    "<li>Accounts are created with a Silo key, and there is a guide "
                    "to getting started.</li>"
                    "<li>New: Now playing, Continue in Silo, New episodes ready for "
                    "you, What did you think?, Popular on Hyggeren, the In Silo box "
                    "on title pages, requests, messages, Hyggeren Wrapped, "
                    "Getting started, Latest tracked, unmatched titles and syncing "
                    "of ratings and watchlist.</li>"
                    "<li>Also new: friends, recommendations and shared lists, New "
                    "on Hyggeren for you, milestones and badges, Stalled, phone "
                    "notifications, the Weekly overview by mail, and English or "
                    "Danish following the browser.</li>"
                    "<li>On a phone there is a menu bar at the bottom of the "
                    "screen.</li>"
                    "<li>Hidden: manga, comics, games and board games, “Create "
                    "custom”, Calendar, About and Advanced.</li>"
                    "</ul>",
                ),
            ],
        },
    ]
