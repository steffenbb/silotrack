"""The project's URLs plus the admin, which tests run with switched off."""

from django.contrib import admin
from django.urls import path

from config.urls import urlpatterns as project_urlpatterns

urlpatterns = [path("admin/", admin.site.urls), *project_urlpatterns]
