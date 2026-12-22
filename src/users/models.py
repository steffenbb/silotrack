import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_celery_beat.models import PeriodicTask
from django_celery_results.models import TaskResult

from app.models import Item, MediaTypes, Status
from users import helpers

EXCLUDED_SEARCH_TYPES = [MediaTypes.SEASON.value, MediaTypes.EPISODE.value]

VALID_SEARCH_TYPES = [
    value for value in MediaTypes.values if value not in EXCLUDED_SEARCH_TYPES
]

# Sentinel for an unconfigured watch provider region.
WATCH_PROVIDER_REGION_UNSET = "UNSET"


def generate_token():
    """Generate a user token."""
    return secrets.token_urlsafe(24)


class HomeSortChoices(models.TextChoices):
    """Choices for home page sort options."""

    UPCOMING = "upcoming", _("Upcoming")
    RECENT = "recent", _("Recent")
    COMPLETION = "completion", _("Completion")
    EPISODES_LEFT = "episodes_left", _("Episodes Left")
    TITLE = "title", _("Title")


class MediaSortChoices(models.TextChoices):
    """Choices for media list sort options."""

    SCORE = "score", _("Rating")
    TITLE = "title", _("Title")
    PROGRESS = "progress", _("Progress")
    START_DATE = "start_date", _("Start Date")
    END_DATE = "end_date", _("End Date")


class MediaStatusChoices(models.TextChoices):
    """Choices for media list status options."""

    ALL = "All", _("All")
    COMPLETED = Status.COMPLETED.value, Status.COMPLETED.label
    IN_PROGRESS = Status.IN_PROGRESS.value, Status.IN_PROGRESS.label
    PLANNING = Status.PLANNING.value, Status.PLANNING.label
    PAUSED = Status.PAUSED.value, Status.PAUSED.label
    DROPPED = Status.DROPPED.value, Status.DROPPED.label


class LayoutChoices(models.TextChoices):
    """Choices for media list layout options."""

    GRID = "grid", _("Grid")
    TABLE = "table", _("Table")


class CalendarLayoutChoices(models.TextChoices):
    """Choices for calendar layout options."""

    GRID = "grid", _("Grid")
    LIST = "list", _("List")


class ListSortChoices(models.TextChoices):
    """Choices for list sort options."""

    LAST_ITEM_ADDED = "last_item_added", _("Last Item Added")
    NAME = "name", _("Name")
    ITEMS_COUNT = "items_count", _("Items Count")
    NEWEST_FIRST = "newest_first", _("Newest First")


class ListDetailSortChoices(models.TextChoices):
    """Choices for list detail sort options."""

    DATE_ADDED = "date_added", _("Date Added")
    TITLE = "title", _("Title")
    MEDIA_TYPE = "media_type", _("Media Type")


class QuickWatchDateChoices(models.TextChoices):
    """Choices for quick watch date behavior when bulk-marking media as completed."""

    CURRENT_DATE = "current_date", _("Current Date")
    RELEASE_DATE = "release_date", _("Release Date")
    NO_DATE = "no_date", _("No Date")


class DateFormatChoices(models.TextChoices):
    """Choices for date format display."""

    ISO = "Y-m-d", _("2026-01-18 (ISO)")
    EUROPEAN = "d/m/Y", _("18/01/2026 (EU)")
    US = "m/d/Y", _("01/18/2026 (US)")
    LONG = "M j, Y", _("Jan 18, 2026")
    LONG_EU = "j M, Y", _("18 Jan, 2026")


class TimeFormatChoices(models.TextChoices):
    """Choices for time format display."""

    HOUR_24 = "H:i", _("14:30 (24-hour)")
    HOUR_12 = "g:i A", _("2:30 PM (12-hour)")


class WeekStartDayChoices(models.TextChoices):
    """Choices for week start day."""

    MONDAY = "monday", _("Monday")
    SUNDAY = "sunday", _("Sunday")


def default_browser_language():
    """Until a user's browser has been seen: the server's language."""
    return "da" if settings.LANGUAGE_CODE.lower().startswith("da") else "en"


class User(AbstractUser):
    """Custom user model."""

    is_demo = models.BooleanField(default=False)

    profile_private = models.BooleanField(
        default=True, help_text=_("Toggle profile visibility to anonymous users")
    )

    last_search_type = models.CharField(
        max_length=10,
        default=MediaTypes.TV.value,
        choices=MediaTypes.choices,
    )

    home_sort = models.CharField(
        max_length=20,
        default=HomeSortChoices.UPCOMING,
        choices=HomeSortChoices,
    )
    home_hide_unreleased = models.BooleanField(
        default=False,
        help_text=_("Hide unreleased media from the home page"),
    )

    # Media type preferences: TV Shows
    tv_enabled = models.BooleanField(default=True)
    tv_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    tv_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    tv_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: TV Seasons
    season_enabled = models.BooleanField(default=True)
    season_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    season_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    season_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Movies
    movie_enabled = models.BooleanField(default=True)
    movie_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    movie_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    movie_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Anime
    anime_enabled = models.BooleanField(default=True)
    anime_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.TABLE,
        choices=LayoutChoices,
    )
    anime_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    anime_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Manga
    manga_enabled = models.BooleanField(default=True)
    manga_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.TABLE,
        choices=LayoutChoices,
    )
    manga_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    manga_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Games
    game_enabled = models.BooleanField(default=True)
    game_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    game_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    game_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Books
    book_enabled = models.BooleanField(default=True)
    book_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    book_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    book_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Comics
    comic_enabled = models.BooleanField(default=True)
    comic_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    comic_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    comic_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Media type preferences: Board Games
    boardgame_enabled = models.BooleanField(default=True)
    boardgame_layout = models.CharField(
        max_length=20,
        default=LayoutChoices.GRID,
        choices=LayoutChoices,
    )
    boardgame_sort = models.CharField(
        max_length=20,
        default=MediaSortChoices.SCORE,
        choices=MediaSortChoices,
    )
    boardgame_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # UI preferences
    clickable_media_cards = models.BooleanField(
        default=False,
        help_text=_("Hide hover overlay on touch devices"),
    )

    obfuscate_unseen_episodes = models.BooleanField(
        default=False,
        help_text=_("Blur unseen episode images and descriptions"),
    )

    # Tracking settings
    quick_watch_date = models.CharField(
        max_length=20,
        default=QuickWatchDateChoices.CURRENT_DATE,
        choices=QuickWatchDateChoices,
        help_text=_("Date to use when bulk-marking media as completed"),
    )

    date_format = models.CharField(
        max_length=20,
        default=DateFormatChoices.ISO,
        choices=DateFormatChoices,
        help_text=_("Preferred date display format"),
    )
    time_format = models.CharField(
        max_length=20,
        default=TimeFormatChoices.HOUR_24,
        choices=TimeFormatChoices,
        help_text=_("Preferred time display format"),
    )

    week_start_day = models.CharField(
        max_length=10,
        default=WeekStartDayChoices.MONDAY,
        choices=WeekStartDayChoices,
        help_text=_("First day of the week"),
    )

    # "auto" follows the browser: Danish when it asks for Danish, else English
    language = models.CharField(
        max_length=15,
        default="auto",
        help_text=_("Preferred interface language"),
    )
    # The language last worked out from the browser, for mails and pushes
    browser_language = models.CharField(max_length=15, default=default_browser_language)

    # Progress bar
    progress_bar = models.BooleanField(
        default=True,
        help_text=_("Show progress bar"),
    )

    # Hide completed recommendations
    hide_completed_recommendations = models.BooleanField(
        default=False,
        help_text=_("Hide completed media in recommendations"),
    )

    # Hide zero ratings
    hide_zero_rating = models.BooleanField(
        default=False,
        help_text=_("Hide zero ratings from media cards"),
    )

    # Show adult titles
    show_adult_titles = models.BooleanField(
        default=True,
        help_text=_("Show adult titles in search results"),
    )

    # Watch provider region
    watch_provider_region = models.CharField(
        max_length=5,
        default=WATCH_PROVIDER_REGION_UNSET,
        help_text=_("Region to show watch providers for"),
    )

    # Calendar preferences
    calendar_layout = models.CharField(
        max_length=20,
        default=CalendarLayoutChoices.GRID,
        choices=CalendarLayoutChoices,
    )

    # Lists preferences
    lists_sort = models.CharField(
        max_length=20,
        default=ListSortChoices.LAST_ITEM_ADDED,
        choices=ListSortChoices,
    )
    list_detail_sort = models.CharField(
        max_length=20,
        default=ListDetailSortChoices.DATE_ADDED,
        choices=ListDetailSortChoices,
    )
    list_detail_status = models.CharField(
        max_length=20,
        default=MediaStatusChoices.ALL,
        choices=MediaStatusChoices,
    )

    # Notification settings
    notification_urls = models.TextField(
        blank=True,
        help_text=_("Apprise URLs for notifications"),
    )
    notification_excluded_items = models.ManyToManyField(
        Item,
        related_name="excluded_by_users",
        blank=True,
        help_text=_("Items excluded from notifications"),
    )
    release_notifications_enabled = models.BooleanField(
        default=True,
        help_text=_("Receive notifications for recently released media"),
    )
    daily_digest_enabled = models.BooleanField(
        default=True,
        help_text=_("Receive a daily digest of upcoming releases"),
    )

    # Integration settings
    token = models.CharField(
        max_length=32,
        unique=True,
        default=generate_token,
        help_text=_("Token for external integrations"),
    )
    plex_usernames = models.TextField(
        blank=True,
        help_text=_("Comma-separated list of Plex usernames for webhook matching"),
    )
    jellyfin_mark_played_enabled = models.BooleanField(
        default=False,
        help_text=_("Process Jellyfin MarkPlayed webhook events"),
    )
    jellyfin_mark_unplayed_enabled = models.BooleanField(
        default=False,
        help_text=_("Process Jellyfin MarkUnplayed webhook events"),
    )
    # Silo connection, used by the Silo bridge. The API key is stored
    # encrypted with the same key as the import OAuth tokens.
    silo_api_key = models.TextField(blank=True, default="")
    silo_profile_id = models.CharField(max_length=64, blank=True, default="")
    silo_profile_name = models.CharField(max_length=255, blank=True, default="")
    # The Silo login name, so the account can sign in with its Silo password
    silo_username = models.CharField(max_length=150, blank=True, default="")
    silo_connected_at = models.DateTimeField(null=True, blank=True)
    silo_last_sync_at = models.DateTimeField(null=True, blank=True)
    silo_last_error = models.TextField(blank=True, default="")
    # Newest Silo watch already copied here; the periodic sync starts after it
    silo_synced_until = models.DateTimeField(null=True, blank=True)
    # Ratings and watchlist sync with Silo, and the newest Silo rating copied
    silo_sync_ratings = models.BooleanField(default=True)
    silo_sync_watchlist = models.BooleanField(default=True)
    silo_ratings_synced_until = models.DateTimeField(null=True, blank=True)
    # The Silo password, encrypted like the API key, so admins can change the
    # user's Silo start screen at any time (kept from setup, sign-in and resets)
    silo_password = models.TextField(blank=True, default="")
    # Mail: the weekly digest, and reminders about a Silo key that lacks
    # permissions (at most MAX_PERMISSION_MAILS, a month apart)
    weekly_digest_enabled = models.BooleanField(default=True)
    # The Home card asking for an email address was closed for good
    email_prompt_dismissed = models.BooleanField(default=False)
    # The Home card about SiloBooks was closed or followed (stays gone on
    # every device). Done from the start for new users: their welcome mail
    # has the link; users from before it came get the card (migration 0098)
    books_prompt_done = models.BooleanField(default=True)
    # Friends: whether friends may see what the user watches and rates
    share_with_friends = models.BooleanField(default=True)
    # Home: milestones already celebrated, and stalled series put off until a date
    milestones_seen = models.JSONField(default=list, blank=True)
    stalled_snoozed = models.JSONField(default=dict, blank=True)
    # Opdag: {"welcomed": bool, "never": [genre keys], "saved": [{"name", "query"}]}
    discover_prefs = models.JSONField(default=dict, blank=True)
    # Push notifications to the installed app, by kind
    push_episodes = models.BooleanField(default=True)
    push_silo = models.BooleanField(default=True)
    # SiloTrack's own rows on the Silo start screen, kept up to date daily
    silo_rows = models.BooleanField(default=True)
    push_friends = models.BooleanField(default=True)
    permission_mails_sent = models.PositiveSmallIntegerField(default=0)
    permission_mail_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["username"]
        constraints = [
            models.CheckConstraint(
                name="last_search_type_valid",
                condition=models.Q(last_search_type__in=VALID_SEARCH_TYPES),
            ),
            models.CheckConstraint(
                name="home_sort_valid",
                condition=models.Q(home_sort__in=HomeSortChoices.values),
            ),
            models.CheckConstraint(
                name="tv_layout_valid",
                condition=models.Q(tv_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="season_layout_valid",
                condition=models.Q(season_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="movie_layout_valid",
                condition=models.Q(movie_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="anime_layout_valid",
                condition=models.Q(anime_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="manga_layout_valid",
                condition=models.Q(manga_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="game_layout_valid",
                condition=models.Q(game_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="book_layout_valid",
                condition=models.Q(book_layout__in=LayoutChoices.values),
            ),
            models.CheckConstraint(
                name="tv_sort_valid",
                condition=models.Q(tv_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="season_sort_valid",
                condition=models.Q(season_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="movie_sort_valid",
                condition=models.Q(movie_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="anime_sort_valid",
                condition=models.Q(anime_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="manga_sort_valid",
                condition=models.Q(manga_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="game_sort_valid",
                condition=models.Q(game_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="book_sort_valid",
                condition=models.Q(book_sort__in=MediaSortChoices.values),
            ),
            models.CheckConstraint(
                name="calendar_layout_valid",
                condition=models.Q(calendar_layout__in=CalendarLayoutChoices.values),
            ),
            models.CheckConstraint(
                name="lists_sort_valid",
                condition=models.Q(lists_sort__in=ListSortChoices.values),
            ),
            models.CheckConstraint(
                name="list_detail_sort_valid",
                condition=models.Q(list_detail_sort__in=ListDetailSortChoices.values),
            ),
            models.CheckConstraint(
                name="list_detail_status_valid",
                condition=models.Q(list_detail_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="tv_status_valid",
                condition=models.Q(tv_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="season_status_valid",
                condition=models.Q(season_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="movie_status_valid",
                condition=models.Q(movie_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="anime_status_valid",
                condition=models.Q(anime_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="manga_status_valid",
                condition=models.Q(manga_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="game_status_valid",
                condition=models.Q(game_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="book_status_valid",
                condition=models.Q(book_status__in=MediaStatusChoices.values),
            ),
            models.CheckConstraint(
                name="quick_watch_date_valid",
                condition=models.Q(quick_watch_date__in=QuickWatchDateChoices.values),
            ),
            models.CheckConstraint(
                name="week_start_day_valid",
                condition=models.Q(week_start_day__in=WeekStartDayChoices.values),
            ),
        ]
        indexes = [
            models.Index(fields=["silo_profile_id"]),
            models.Index(fields=["silo_username"]),
        ]

    @property
    def ui_language(self):
        """The language to show this user: their choice, or their browser's."""
        if self.language == "auto":
            return self.browser_language or "da"
        return self.language

    def update_preference(self, field_name, new_value):
        """
        Update user preference if the new value is valid and different from current.

        Args:
            field_name: The name of the field to update
            new_value: The new value to set

        Returns:
            The value that was set (or the original value if invalid)
        """
        current_value = getattr(self, field_name)
        preference_value = self.get_valid_preference(field_name, new_value)

        if preference_value != current_value:
            setattr(self, field_name, preference_value)
            self.save(update_fields=[field_name])

        return preference_value

    def get_valid_preference(self, field_name, new_value):
        """
        Return a valid preference value without saving it.

        Args:
            field_name: The name of the field to validate against
            new_value: The new value to check

        Returns:
            The new value if valid, otherwise the current field value.
        """
        # If no new value provided, return current value
        if new_value is None:
            return getattr(self, field_name)

        # Special case for last_search_type
        if field_name == "last_search_type" and new_value not in VALID_SEARCH_TYPES:
            return getattr(self, field_name)

        field = self._meta.get_field(field_name)
        # Check if the field has choices
        if hasattr(field, "choices") and field.choices:
            # Get valid values from field choices
            valid_values = [choice[0] for choice in field.choices]

            # If the new value is not valid, return current value
            if new_value not in valid_values:
                return getattr(self, field_name)

        return new_value

    def resolve_watch_date(self, now, release_date):
        """
        Resolve the appropriate watch date based on user preference.

        Args:
            now: Pre-calculated current datetime
            release_date: The release/air date for the specific media item

        Returns:
            datetime or None based on user preference
        """
        if self.quick_watch_date == QuickWatchDateChoices.NO_DATE:
            return None

        if self.quick_watch_date == QuickWatchDateChoices.RELEASE_DATE:
            return release_date  # Will be None if not available in metadata

        # CURRENT_DATE is the default
        return now

    def get_enabled_media_types(self):
        """Return a list of enabled media type values based on user preferences."""
        enabled_types = []

        for media_type in MediaTypes.values:
            if (
                media_type == MediaTypes.EPISODE.value
                or media_type in settings.HIDDEN_MEDIA_TYPES
            ):
                continue

            enabled_field = f"{media_type}_enabled"
            if getattr(self, enabled_field, False):
                enabled_types.append(media_type)

        return enabled_types

    def get_active_media_types(self):
        """Return a list of active media type values based on user preferences."""
        enabled_types = self.get_enabled_media_types()

        # Add season if TV is enabled (and season isn't already in the list)
        if (
            MediaTypes.TV.value in enabled_types
            and MediaTypes.SEASON.value not in enabled_types
        ):
            enabled_types.insert(0, MediaTypes.SEASON.value)

        return enabled_types

    def get_import_tasks(self):
        """Return import tasks history and schedules for the user."""
        import_tasks = {
            "trakt": "Import from Trakt",
            "simkl": "Import from SIMKL",
            "myanimelist": "Import from MyAnimeList",
            "anilist": "Import from AniList",
            "kitsu": "Import from Kitsu",
            "yamtrack": "Import from Yamtrack",
            "hltb": "Import from HowLongToBeat",
            "steam": "Import from Steam",
            "imdb": "Import from IMDB",
            "goodreads": "Import from GoodReads",
        }

        # Reverse mapping to get source from task name
        task_to_source = {v: k for k, v in import_tasks.items()}

        task_result_filter_text = f"'user_id': {self.id},"

        # Get all task results for this user
        task_results = TaskResult.objects.filter(
            task_kwargs__contains=task_result_filter_text,
            task_name__in=import_tasks.values(),
        ).order_by(
            "-date_done",
        )  # Most recent first

        # Build results list
        results = []
        for task in task_results:
            source = task_to_source[task.task_name]
            processed_task = helpers.process_task_result(task)
            results.append(
                {
                    "task": processed_task,
                    "source": source,
                    "date": task.date_done,
                    "status": task.status,
                    "summary": processed_task.summary,
                    "errors": processed_task.errors,
                },
            )

        # Get periodic tasks with their crontab schedules
        periodic_tasks_filter_text = f'"user_id": {self.id},'
        periodic_tasks = PeriodicTask.objects.filter(
            task__in=import_tasks.values(),
            kwargs__contains=periodic_tasks_filter_text,
            enabled=True,
        ).select_related("crontab")

        # Build schedules list
        schedules = []
        for periodic_task in periodic_tasks:
            source = task_to_source.get(periodic_task.task, "unknown")

            # Extract username from task name if available
            username = ""
            if " for " in periodic_task.name:
                username = periodic_task.name.split(" for ")[1].split(" at ")[0]

            schedule_info = helpers.get_next_run_info(periodic_task)
            if schedule_info:
                schedules.append(
                    {
                        "task": periodic_task,
                        "source": source,
                        "username": username,
                        "last_run": periodic_task.last_run_at,
                        "next_run": schedule_info["next_run"],
                        "schedule": schedule_info["frequency"],
                        "mode": schedule_info["mode"],
                    },
                )

        return {
            "results": results,
            "schedules": schedules,
        }

    def regenerate_token(self):
        """Regenerate the user's token."""
        self.token = generate_token()
        self.save(update_fields=["token"])


class SiloUnmatched(models.Model):
    """A Silo title that could not be recorded here, shown on Integrations."""

    REASON_UNMATCHED = "unmatched"
    REASON_FAILED = "failed"
    REASON_NOT_IN_CATALOG = "not in catalog"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="silo_unmatched",
    )
    content_id = models.CharField(max_length=255)
    title = models.CharField(max_length=500, blank=True, default="")
    reason = models.CharField(max_length=32)
    watched_at = models.DateTimeField(null=True, blank=True)
    last_tried_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["-watched_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "content_id"],
                name="unique_silo_unmatched_per_user",
            ),
        ]

    def __str__(self):
        """Return the title, or the Silo ID when the title is unknown."""
        return self.title or self.content_id


class SiloOnboarding(models.Model):
    """A welcome link for a Silo user, made by an admin; it works for 7 days.

    The page shows the user's login, how to start watching, and that their
    SiloTrack account is ready. The password is only kept (encrypted)
    while the link works, and only if the admin chose to show it.
    """

    token = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="silo_onboardings",
    )
    silo_username = models.CharField(max_length=150)
    password = models.TextField(blank=True, default="")
    # True when this link's setup made the SiloTrack account, so the
    # account's password is the Silo password
    account_created = models.BooleanField(default=False)
    # Silo's "Connect apps" details for Jellyfin apps, read at setup
    jellyfin_url = models.CharField(max_length=500, blank=True, default="")
    jellyfin_server_name = models.CharField(max_length=200, blank=True, default="")
    jellyfin_username = models.CharField(max_length=150, blank=True, default="")
    jellyfin_uses_silo_password = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    first_opened_at = models.DateTimeField(null=True, blank=True)
    # Accounts made for the household's other Silo profiles (list of username/profile dicts)
    extra_accounts = models.JSONField(default=list, blank=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["-created_at"]

    def __str__(self):
        """Name the link after its user."""
        return f"Onboarding for {self.silo_username}"

    @property
    def jellyfin_details(self):
        """How Jellyfin apps sign in, as read from Silo at setup."""
        return {
            # The configured address wins: the domain may have moved since setup
            "url": settings.SILO_JELLYFIN_URL or self.jellyfin_url,
            "server_name": self.jellyfin_server_name,
            "username": self.jellyfin_username or self.silo_username,
            "uses_silo_password": self.jellyfin_uses_silo_password,
        }

    @property
    def is_active(self):
        """Whether the link still works."""
        return not self.revoked and self.expires_at > timezone.now()

    def forget_password_if_done(self):
        """Delete the stored password once the link no longer works."""
        if self.password and not self.is_active:
            self.password = ""
            self.save(update_fields=["password"])


class SiloPreset(models.Model):
    """The editable Silo start screen preset; one row, made on first save."""

    data = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        """Name the preset."""
        return "Silo preset"

    @classmethod
    def current(cls):
        """Return the saved preset, or the built-in one."""
        # Imported here: integrations imports this module's models
        from integrations import silo_preset

        row = cls.objects.first()
        return row.data if row else silo_preset.DEFAULT_PRESET

    @classmethod
    def save_current(cls, data):
        """Store data as the preset."""
        row = cls.objects.first() or cls(data=data)
        row.data = data
        row.save()


class SiloManagerLogin(models.Model):
    """The Silo organization admin login SiloTrack uses; one row.

    The password is encrypted with a key made from the server's SECRET, which
    is not in the database or its backups. Pages never show it; admins can
    only replace or remove it.
    """

    username = models.CharField(max_length=150)
    password = models.TextField()
    organization_id = models.CharField(max_length=64, blank=True, default="")
    organization_name = models.CharField(max_length=255, blank=True, default="")
    saved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    saved_at = models.DateTimeField(auto_now=True)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    def __str__(self):
        """Name the login without revealing it."""
        return "Silo manager login"

    @classmethod
    def current(cls):
        """Return the saved login, or None."""
        return cls.objects.first()

    def credentials(self):
        """Return (username, password); only for signing in to Silo."""
        # Imported here: integrations imports this module's models
        from integrations.imports import helpers

        return self.username, helpers.decrypt(self.password)


class SiloPersonalLibraries(models.Model):
    """Libraries SiloTrack gave one Silo person outside their group.

    Silo keeps the real setting (the person's own access group); this
    remembers what was chosen and where their profiles were before.
    """

    account_id = models.CharField(max_length=64, unique=True)
    email = models.CharField(max_length=254, blank=True, default="")
    # None: every library
    library_ids = models.JSONField(null=True, blank=True)
    # The groups the person's profiles were in before getting their own:
    # {profile id: group id}, to move them back
    previous_groups = models.JSONField(default=dict, blank=True)
    applied_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    applied_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        """Name the record."""
        return f"Personal Silo libraries for {self.email or self.account_id}"


class MailMessage(models.Model):
    """One mail sent through Resend, and what Resend last said about it."""

    class Kind(models.TextChoices):
        WELCOME = "welcome", "Velkomst"
        PASSWORD = "password", "Ny adgangskode"
        PERMISSIONS = "permissions", "Manglende rettigheder"
        DIGEST = "digest", "Ugens overblik"
        FRIEND = "friend", "Venneanmodning"
        BOOKS = "books", "Lydbøger og e-bøger"
        TEST = "test", "Test"

    STATUS_LABELS = {
        "queued": "I kø",
        "sent": "Sendt",
        "delivered": "Leveret",
        "delivery_delayed": "Forsinket",
        "bounced": "Afvist",
        "complained": "Markeret som spam",
        "failed": "Fejlede",
        "suppressed": "Blokeret",
        "opened": "Åbnet",
        "clicked": "Klikket",
    }
    BAD = ("bounced", "complained", "failed", "suppressed")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="mails",
    )
    onboarding = models.ForeignKey(
        SiloOnboarding,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="mails",
    )
    to = models.CharField(max_length=254)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    subject = models.CharField(max_length=255)
    resend_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    status = models.CharField(max_length=20, default="queued")
    status_at = models.DateTimeField(null=True, blank=True)
    detail = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["-created_at"]

    def __str__(self):
        """Name the mail."""
        return f"{self.get_kind_display()} til {self.to}"

    @property
    def status_label(self):
        """The status in Danish."""
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def is_bad(self):
        """Whether the mail did not reach the user."""
        return self.status in self.BAD


class PushSubscription(models.Model):
    """A browser or installed app that may receive push notifications."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        """The user and the push service."""
        return f"{self.user} · {self.endpoint[:40]}"


class NewSeasonAlert(models.Model):
    """A series the user finished, followed for new seasons in Silo.

    One row per user and series. seen_season is the highest season Silo had
    at the last check; season is set while there is a new one the user has
    not seen (and not closed on Home).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="season_alerts",
    )
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="+")
    seen_season = models.PositiveSmallIntegerField(default=0)
    season = models.PositiveSmallIntegerField(null=True, blank=True)
    alerted_at = models.DateTimeField(null=True, blank=True)
    dismissed = models.BooleanField(default=False)

    class Meta:
        """One row per user and series."""

        constraints = [
            models.UniqueConstraint(
                fields=["user", "item"], name="one_season_alert_per_series"
            ),
        ]

    def __str__(self):
        """The user, series and new season."""
        return f"{self.user} · {self.item} · S{self.season or '-'}"


class SiloTitle(models.Model):
    """A movie or series in Silo, shared by everyone who can see it.

    Read in the background from users' Silo catalogs (integrations
    .silo_catalog) and filled in from TMDB once: poster, directors, top cast
    and the film's collection. Pages read it instead of asking Silo.
    """

    content_id = models.CharField(max_length=100, primary_key=True)
    media_type = models.CharField(max_length=10)  # movie or tv
    tmdb_id = models.CharField(max_length=20, db_index=True)
    title = models.CharField(max_length=500)
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    genres = models.JSONField(default=list, blank=True)
    keywords = models.JSONField(default=list, blank=True)
    original_language = models.CharField(max_length=12, blank=True, default="")
    runtime = models.PositiveIntegerField(null=True, blank=True)  # minutes
    rating = models.FloatField(null=True, blank=True)  # TMDB, else IMDb
    content_rating = models.CharField(max_length=20, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    added_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    # From TMDB, once
    image = models.URLField(max_length=500, blank=True, default="")
    backdrop = models.URLField(max_length=500, blank=True, default="")
    vote_count = models.PositiveIntegerField(default=0)
    popularity = models.FloatField(default=0)
    collection_id = models.CharField(
        max_length=20, blank=True, default="", db_index=True
    )
    collection_name = models.CharField(max_length=300, blank=True, default="")
    countries = models.JSONField(default=list, blank=True)  # ISO codes
    directors = models.JSONField(default=list, blank=True)  # [[tmdb id, name]]
    cast = models.JSONField(default=list, blank=True)  # [[tmdb id, name]]
    # TMDB's "people who liked this also liked", best first, as "movie:123"
    recommends = models.JSONField(default=list, blank=True)
    enriched_at = models.DateTimeField(null=True, blank=True)
    links_at = models.DateTimeField(null=True, blank=True)  # when recommends was read
    keywords_at = models.DateTimeField(
        null=True, blank=True
    )  # when TMDB's keywords were read
    # Trakt's related titles (from what its users watch), best first, as "movie:123"
    cowatch = models.JSONField(default=list, blank=True)
    cowatch_at = models.DateTimeField(null=True, blank=True)
    # Trakt's own numbers: its users' rating (0-10) and votes, and how many watched it
    trakt_rating = models.FloatField(null=True, blank=True)
    trakt_votes = models.PositiveIntegerField(default=0)
    trakt_watchers = models.PositiveIntegerField(default=0)
    trakt_plays = models.PositiveIntegerField(default=0)
    trakt_lists = models.PositiveIntegerField(
        default=0
    )  # on how many Trakt users' lists
    trakt_collectors = models.PositiveIntegerField(default=0)
    # Trakt's genres, finer than TMDB's ("holiday", "superhero", "sports"): evidence for tags
    trakt_genres = models.JSONField(default=list, blank=True)
    trakt_at = models.DateTimeField(null=True, blank=True)
    # TMDB's Danish texts, shown when the page is in Danish (title only for Danish titles)
    title_da = models.CharField(max_length=500, blank=True, default="")
    overview_da = models.TextField(blank=True, default="")
    translated_at = models.DateTimeField(null=True, blank=True)
    # Our own Danish plot text (integrations.danish_plots), for titles TMDB has none for
    overview_ai = models.TextField(blank=True, default="")

    class Meta:
        """Looked up by TMDB id."""

        indexes = [models.Index(fields=["media_type", "tmdb_id"])]

    def __str__(self):
        """Title and year."""
        return f"{self.title} ({self.year or '?'})"


class SiloVisible(models.Model):
    """The Silo titles one user's profile can see, as content ids."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="silo_visible",
    )
    content_ids = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)
    full_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        """The user and how many titles."""
        return f"{self.user} · {len(self.content_ids)}"


class SiloCollection(models.Model):
    """A personal Silo collection SiloTrack keeps up to date.

    kind is one of the managed rows ("foryou", "because", "friends",
    "season", "top"), a library page's "Til dig" row ("foryou-movie",
    "foryou-tv") or "list" for a SiloTrack list shown in Silo (key is
    the list id).
    members is what both sides held after the last sync, so a change on
    either side can be told apart from one on the other.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="silo_collections",
    )
    kind = models.CharField(max_length=20)
    key = models.CharField(max_length=40, blank=True, default="")
    silo_id = models.CharField(max_length=80, blank=True, default="")
    name = models.CharField(max_length=300, blank=True, default="")
    members = models.JSONField(default=list, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True, default="")
    # "Til dig" rows: how many titles were shown, and how many of those the
    # user then started or watched (counted when the row gets a new mix)
    shown_count = models.PositiveIntegerField(default=0)
    started_count = models.PositiveIntegerField(default=0)
    # The same, fading (half after two weeks) and counting only titles on the
    # row's first screen while the user watches in Silo: what the layout learns from
    shown_recent = models.FloatField(default=0.0)
    started_recent = models.FloatField(default=0.0)
    counted_at = models.DateTimeField(null=True, blank=True)
    window = models.PositiveIntegerField(default=0)  # the rotation window it holds
    # When the row was last worked out anew (its titles chosen); a row lives
    # until silo_collections.ROW_LIFETIME hours later, or until it goes stale
    built_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """One per kind (and list) per user."""

        constraints = [
            models.UniqueConstraint(
                fields=["user", "kind", "key"], name="one_silo_collection_per_kind"
            ),
        ]

    def __str__(self):
        """The collection's name."""
        return f"{self.user} {self.kind} {self.name}"
