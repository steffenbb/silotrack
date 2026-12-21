from django.urls import path

from users import mail, push_views, silo_onboarding, silo_signup, views

urlpatterns = [
    path("settings/account", views.account, name="account"),
    path("settings/notifications", views.notifications, name="notifications"),
    path("push/tilmeld", push_views.subscribe, name="push_subscribe"),
    path("push/afmeld", push_views.unsubscribe, name="push_unsubscribe"),
    path("push/test", push_views.test, name="push_test"),
    path("push/indstillinger", push_views.settings_view, name="push_settings"),
    path("notifications/search/", views.search_items, name="search_notification_items"),
    path(
        "notifications/exclude/",
        views.exclude_item,
        name="exclude_notification_item",
    ),
    path(
        "notifications/include/",
        views.include_item,
        name="include_notification_item",
    ),
    path("test_notification", views.test_notification, name="test_notification"),
    path("settings/preferences", views.preferences, name="preferences"),
    path("settings/silo-rows", views.silo_rows_language, name="silo_rows_language"),
    path("settings/integrations", views.integrations, name="integrations"),
    path("settings/import", views.import_data, name="import_data"),
    path("settings/export", views.export_data, name="export_data"),
    path("settings/advanced", views.advanced, name="advanced"),
    path("settings/about", views.about, name="about"),
    path(
        "delete_import_schedule",
        views.delete_import_schedule,
        name="delete_import_schedule",
    ),
    path("regenerate_token", views.regenerate_token, name="regenerate_token"),
    path("clear_search_cache", views.clear_search_cache, name="clear_search_cache"),
    path(
        "update_plex_usernames",
        views.update_plex_usernames,
        name="update_plex_usernames",
    ),
    path(
        "update_jellyfin_webhook_events",
        views.update_jellyfin_webhook_events,
        name="update_jellyfin_webhook_events",
    ),
    path("connect_silo", views.connect_silo, name="connect_silo"),
    path(
        "choose_silo_profile",
        views.choose_silo_profile,
        name="choose_silo_profile",
    ),
    path("disconnect_silo", views.disconnect_silo, name="disconnect_silo"),
    path("signup/silo", silo_signup.silo_signup, name="silo_signup"),
    path("velkommen/<str:token>", silo_onboarding.welcome, name="silo_welcome"),
    path("kom-i-gang", silo_onboarding.getting_started, name="getting_started"),
    path("mail/resend-webhook", mail.webhook, name="mail_webhook"),
    path("mail/stop/<str:token>", mail.unsubscribe, name="mail_unsubscribe"),
    path("silo/import", views.start_silo_import, name="start_silo_import"),
    path("silo/export", views.start_silo_export, name="start_silo_export"),
    path(
        "silo/retry-unmatched",
        views.retry_silo_unmatched,
        name="retry_silo_unmatched",
    ),
    path("silo/progress", views.silo_progress, name="silo_progress"),
]
