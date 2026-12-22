from django.urls import path, register_converter

from app import converters, views, views_discover

register_converter(converters.MediaTypeChecker, "media_type")
register_converter(converters.SourceChecker, "source")


urlpatterns = [
    path("", views.home, name="home"),
    path(
        "home/dismiss-email",
        views.dismiss_email_prompt,
        name="dismiss_email_prompt",
    ),
    path("home/luk-boeger", views.dismiss_books_prompt, name="dismiss_books_prompt"),
    path("silobooks", views.open_books, name="open_books"),
    path("planlagt", views.planned, name="planned"),
    path("opdag", views_discover.discover_page, name="discover"),
    path("opdag/resultater", views_discover.discover_results, name="discover_results"),
    path("opdag/beskrivelse", views_discover.describe_search, name="describe_search"),
    path(
        "opdag/hvorfor-tekst",
        views_discover.discover_why_sentence,
        name="discover_why_sentence",
    ),
    path("serie/resume", views_discover.season_recap, name="season_recap"),
    path("opdag/overrask", views_discover.discover_surprise, name="discover_surprise"),
    path(
        "opdag/del/<str:name>", views_discover.discover_section, name="discover_section"
    ),
    path("opdag/planlaeg", views_discover.plan_title, name="discover_plan"),
    path("opdag/skjul", views_discover.hide_title, name="discover_hide"),
    path("opdag/oensk", views_discover.request_title, name="discover_request"),
    path("opdag/luk", views_discover.dismiss_card, name="discover_dismiss"),
    path("opdag/personer", views_discover.people_search, name="people_search"),
    path("opdag/hvorfor", views_discover.discover_why, name="discover_why"),
    path("opdag/set", views_discover.discover_seen, name="discover_seen"),
    path("opdag/mere-af", views_discover.discover_more_like, name="discover_more_like"),
    path("opdag/smagstest", views_discover.discover_quick, name="discover_quick"),
    path(
        "opdag/smagstest/svar",
        views_discover.discover_quick_answer,
        name="discover_quick_answer",
    ),
    path(
        "opdag/smag/ark",
        views_discover.discover_taste_sheet,
        name="discover_taste_sheet",
    ),
    path("opdag/smag/aldrig", views_discover.discover_never, name="discover_never"),
    path(
        "opdag/gem", views_discover.discover_save_filters, name="discover_save_filters"
    ),
    path("home/til-dig", views_discover.home_discover, name="home_discover"),
    path("opdag/faerdig", views_discover.finish_title, name="finish_title"),
    path("opdag/titel", views_discover.title_discovery, name="title_discovery"),
    path("opdag/smag", views_discover.taste_picker, name="taste_picker"),
    path("opdag/smag/vaelg", views_discover.taste_pick, name="taste_pick"),
    path("opdag/smag/type", views_discover.taste_tag, name="taste_tag"),
    path("person/<int:person_id>", views_discover.person_page, name="person_short"),
    path(
        "person/<int:person_id>/foelg",
        views_discover.follow_person,
        name="follow_person",
    ),
    path(
        "person/<int:person_id>/<str:slug>", views_discover.person_page, name="person"
    ),
    path("silo/now-playing", views.silo_now_playing, name="silo_now_playing"),
    path("silo/continue", views.silo_continue, name="silo_continue"),
    path("<str:username>/<media_type:media_type>", views.media_list, name="medialist"),
    path("search", views.media_search, name="search"),
    path("search/forslag", views.search_suggest, name="search_suggest"),
    path(
        "details/<source:source>/<media_type:media_type>/<str:media_id>/<str:title>",
        views.media_details,
        name="media_details",
    ),
    path(
        "details/<source:source>/tv/<str:media_id>/<str:title>/season/<int:season_number>",
        views.season_details,
        name="season_details",
    ),
    path(
        "update-score/<media_type:media_type>/<int:instance_id>",
        views.update_media_score,
        name="update_media_score",
    ),
    path(
        "details/sync/<source:source>/<media_type:media_type>/<str:media_id>",
        views.sync_metadata,
        name="sync_metadata",
    ),
    path(
        "details/sync/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.sync_metadata,
        name="sync_metadata",
    ),
    path(
        "track_modal/<source:source>/<media_type:media_type>/<str:media_id>",
        views.track_modal,
        name="track_modal",
    ),
    path(
        "track_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.track_modal,
        name="track_modal",
    ),
    path(
        "progress_edit/<media_type:media_type>/<int:instance_id>",
        views.progress_edit,
        name="progress_edit",
    ),
    path("media_save", views.media_save, name="media_save"),
    path("media_delete", views.media_delete, name="media_delete"),
    path(
        "user_messages/mark_shown",
        views.mark_user_messages_shown,
        name="mark_user_messages_shown",
    ),
    path("episode_save", views.episode_save, name="episode_save"),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>/<int:episode_number>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "media/history/<str:media_type>/<int:history_id>/delete/",
        views.delete_history_record,
        name="delete_history_record",
    ),
    path("create", views.create_entry, name="create_entry"),
    path("search/parent_tv", views.search_parent_tv, name="search_parent_tv"),
    path(
        "search/parent_season",
        views.search_parent_season,
        name="search_parent_season",
    ),
    path("statistics", views.statistics, name="statistics"),
    path("journal", views.journal, name="journal"),
    path("latest-tracked", views.latest_tracked, name="latest_tracked"),
    path("faq", views.faq_view, name="faq"),
    path("wrapped", views.wrapped, name="wrapped"),
    path("home/upcoming", views.home_upcoming, name="home_upcoming"),
    path("home/milestone", views.home_milestone, name="home_milestone"),
    path("home/milestone/luk", views.dismiss_milestone, name="dismiss_milestone"),
    path("home/stalled", views.home_stalled, name="home_stalled"),
    path("home/boeger", views.home_books, name="home_books"),
    path("home/stalled/<int:tv_id>", views.stalled_action, name="stalled_action"),
    path("wrapped/<int:year>", views.wrapped, name="wrapped_year"),
    path("serviceworker.js", views.service_worker, name="service_worker"),
    path("manifest.webmanifest", views.web_manifest, name="web_manifest"),
]
