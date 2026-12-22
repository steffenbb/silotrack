from django.urls import path

from integrations import book_api, book_bridge, silo_bridge, silo_views, views

urlpatterns = [
    path("silo/title", silo_views.silo_title_panel, name="silo_title_panel"),
    path("silo/request", silo_views.silo_request_title, name="silo_request_title"),
    path("silo/oensker", silo_views.silo_my_requests, name="silo_my_requests"),
    path(
        "silo/liste/<int:list_id>", silo_views.list_silo_toggle, name="list_silo_toggle"
    ),
    path("silo/raekker", silo_views.silo_rows_toggle, name="silo_rows_toggle"),
    path("home/new-episodes", silo_views.home_new_episodes, name="home_new_episodes"),
    path("home/rate", silo_views.home_rate, name="home_rate"),
    path("home/new-seasons", silo_views.home_new_seasons, name="home_new_seasons"),
    path("home/because", silo_views.home_because, name="home_because"),
    path("home/popular", silo_views.home_popular, name="home_popular"),
    path("home/new-for-you", silo_views.home_new_for_you, name="home_new_for_you"),
    path("silo/beskeder", silo_views.silo_notifications, name="silo_notifications"),
    path("silo/beskeder/antal", silo_views.silo_unread_badge, name="silo_unread_badge"),
    path("import/trakt-oauth", views.trakt_oauth, name="trakt_oauth"),
    path(
        "import/trakt/private",
        views.import_trakt_private,
        name="import_trakt_private",
    ),
    path("import/trakt/public", views.import_trakt_public, name="import_trakt_public"),
    path("import/trakt/export", views.import_trakt_export, name="import_trakt_export"),
    path("import/simkl-oauth", views.simkl_oauth, name="simkl_oauth"),
    path(
        "import/simkl_private",
        views.import_simkl_private,
        name="import_simkl_private",
    ),
    path("import/mal", views.import_mal, name="import_mal"),
    path("import/anilist/oauth", views.anilist_oauth, name="import_anilist_oauth"),
    path(
        "import/anilist/private",
        views.import_anilist_private,
        name="import_anilist_private",
    ),
    path(
        "import/anilist/public",
        views.import_anilist_public,
        name="import_anilist_public",
    ),
    path("import/kitsu", views.import_kitsu, name="import_kitsu"),
    path("import/yamtrack", views.import_yamtrack, name="import_yamtrack"),
    path("import/hltb", views.import_hltb, name="import_hltb"),
    path("import/steam", views.import_steam, name="import_steam"),
    path("import/imdb", views.import_imdb, name="import_imdb"),
    path("import/goodreads", views.import_goodreads, name="import_goodreads"),
    path("export/csv", views.export_csv, name="export_csv"),
    path(
        "webhook/jellyfin/<str:token>",
        views.jellyfin_webhook,
        name="jellyfin_webhook",
    ),
    path(
        "webhook/plex/<str:token>",
        views.plex_webhook,
        name="plex_webhook",
    ),
    path(
        "webhook/emby/<str:token>",
        views.emby_webhook,
        name="emby_webhook",
    ),
    path(
        "bridge/silo/users",
        silo_bridge.connected_users,
        name="silo_bridge_users",
    ),
    path(
        "bridge/silo/users/<int:user_id>/status",
        silo_bridge.report_status,
        name="silo_bridge_status",
    ),
    path(
        "bridge/silo/users/<int:user_id>/events",
        silo_bridge.relay_events,
        name="silo_bridge_events",
    ),
    path(
        "bridge/silo/users/<int:user_id>/sync",
        silo_bridge.request_sync,
        name="silo_bridge_sync",
    ),
    path(
        "bridge/books/progress",
        book_bridge.book_progress,
        name="book_bridge_progress",
    ),
    path(
        "bridge/books/silo-key",
        book_bridge.silo_key,
        name="book_bridge_silo_key",
    ),
    path(
        "bridge/books/plan",
        book_bridge.book_plan,
        name="book_bridge_plan",
    ),
    path("bridge/books/friends", book_api.friends, name="book_api_friends"),
    path("bridge/books/recommend", book_api.recommend, name="book_api_recommend"),
    path(
        "bridge/books/recommendations",
        book_api.recommendations,
        name="book_api_recommendations",
    ),
    path(
        "bridge/books/recommendations/<int:recommendation_id>/dismiss",
        book_api.dismiss_recommendation,
        name="book_api_dismiss",
    ),
    path("bridge/books/ratings", book_api.ratings, name="book_api_ratings"),
    path("bridge/books/finished", book_api.finished, name="book_api_finished"),
    path("bridge/books/adaptations", book_api.adaptations, name="book_api_adaptations"),
    path("bridge/people/active", book_api.people_active, name="book_api_people_active"),
    path(
        "bridge/people/follows", book_api.people_follows, name="book_api_people_follows"
    ),
    path(
        "bridge/people/authors", book_api.people_authors, name="book_api_people_authors"
    ),
]
