"""Friends: a request one way, a friendship once the other accepts."""

from django.conf import settings
from django.db import models
from django.db.models import Q


class Friendship(models.Model):
    """A friend request from one user to another, accepted or not yet."""

    class Status(models.TextChoices):
        PENDING = "pending", "Venter"
        ACCEPTED = "accepted", "Venner"

    from_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="friend_requests_sent",
    )
    to_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="friend_requests_received",
    )
    status = models.CharField(max_length=10, choices=Status, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """One request per pair and direction, never to oneself."""

        constraints = [
            models.UniqueConstraint(
                fields=["from_user", "to_user"], name="friendship_once"
            ),
            models.CheckConstraint(
                condition=~Q(from_user=models.F("to_user")),
                name="friendship_not_self",
            ),
        ]

    def __str__(self):
        """Who asked whom, and how it stands."""
        return f"{self.from_user} → {self.to_user} ({self.status})"

    def other(self, user):
        """The user in this friendship who is not `user`."""
        return self.to_user if self.from_user_id == user.id else self.from_user

    @classmethod
    def between(cls, user, other):
        """The friendship or request between two users, either way, or None."""
        return cls.objects.filter(
            Q(from_user=user, to_user=other) | Q(from_user=other, to_user=user),
        ).first()


class Recommendation(models.Model):
    """A title one user recommends to a friend."""

    from_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recommendations_sent",
    )
    to_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recommendations_received",
    )
    item = models.ForeignKey("app.Item", on_delete=models.CASCADE)
    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """The same title once per friend; newest first."""

        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["from_user", "to_user", "item"],
                name="recommendation_once",
            ),
        ]
        indexes = [
            models.Index(fields=["to_user", "dismissed_at"]),
        ]

    def __str__(self):
        """Who recommended what to whom."""
        return f"{self.from_user} → {self.to_user}: {self.item}"
