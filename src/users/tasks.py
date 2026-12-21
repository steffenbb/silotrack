"""Background jobs for users: push notifications."""

from celery import shared_task
from django.contrib.auth import get_user_model

from users import push


# One per notification: keeping a result for each would fill the database
@shared_task(name="Push: send notification", ignore_result=True)
def send_push(user_id, message):
    """Send a push message to all of a user's devices."""
    user = get_user_model().objects.filter(id=user_id).first()
    if user is None:
        return 0
    return push.deliver(user, message)
