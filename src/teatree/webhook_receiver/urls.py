from django.urls import path

from teatree.webhook_receiver import views

urlpatterns = [path(f"hooks/{forge}/", views.receive, {"forge": forge}) for forge in sorted(views.ARMS)]
