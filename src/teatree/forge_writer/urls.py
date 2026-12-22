from django.urls import path

from teatree.forge_writer import views
from teatree.forge_writer.owner_request import Verb

urlpatterns = [
    path("v1/write", views.write),
    path("v1/upload", views.upload),
    path("v1/approve", views.owner_verb, {"verb": Verb.APPROVE}),
    path("v1/merge", views.owner_verb, {"verb": Verb.MERGE}),
    path("v1/note", views.owner_verb, {"verb": Verb.NOTE}),
    path("v1/merge-record", views.merge_record),
    path("v1/health", views.health),
    path("v1/log", views.log),
]
