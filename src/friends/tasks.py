"""Background jobs for friends: the mail about a new friend request."""

from celery import shared_task
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext as _

from friends.models import Friendship
from users import mail
from users.models import MailMessage


@shared_task(name="Mail: friend request")
def mail_friend_request(friendship_id):
    """Tell someone by mail that another user wants to be friends."""
    from friends.services import display_name

    friendship = (
        Friendship.objects.filter(id=friendship_id, status=Friendship.Status.PENDING)
        .select_related("from_user", "to_user")
        .first()
    )
    if friendship is None or not friendship.to_user.email:
        return "nothing to send"
    name = display_name(friendship.from_user)
    with translation.override(friendship.to_user.ui_language):
        message = mail.send(
            friendship.to_user.email,
            MailMessage.Kind.FRIEND,
            _("%(name)s vil gerne være venner med dig på SiloTrack") % {"name": name},
            "mail/friend_request.html",
            {
                "name": name,
                "friends_url": mail.absolute(reverse("friends")),
                "preheader": _(
                    "Sig ja, så kan I se hinandens film og serier og anbefale titler"
                ),
            },
            user=friendship.to_user,
        )
    return message.status
