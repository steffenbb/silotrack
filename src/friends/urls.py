from django.urls import path

from friends import views

urlpatterns = [
    path("venner", views.friends_view, name="friends"),
    path("venner/anmod/<int:user_id>", views.send_request, name="friend_request"),
    path("venner/svar/<int:friendship_id>", views.answer_request, name="friend_answer"),
    path("venner/fjern/<int:user_id>", views.remove_friend, name="friend_remove"),
    path("venner/deling", views.toggle_sharing, name="friend_sharing"),
    path("venner/antal", views.requests_badge, name="friend_requests_badge"),
    path("venner/titel", views.title_panel, name="friend_title_panel"),
    path("venner/anbefal", views.recommend, name="friend_recommend"),
    path(
        "venner/anbefaling/<int:recommendation_id>/skjul",
        views.dismiss_recommendation,
        name="friend_recommendation_dismiss",
    ),
    path("venner/ven/<str:username>", views.friend_page, name="friend_page"),
    path("venner/ven/<str:username>/liste", views.create_list_with, name="friend_list"),
    path(
        "venner/ven/<str:username>/lister/<int:list_id>",
        views.friend_list_view,
        name="friend_list_view",
    ),
    path("home/anbefalet", views.home_recommendations, name="home_recommendations"),
    path("home/venner-ser", views.home_friends_watched, name="home_friends_watched"),
    path("home/venneanmodninger", views.home_requests, name="home_friend_requests"),
]
