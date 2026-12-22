from django.db import models, transaction

from teatree.utils.gitlab_project_path import canonical_project_path


class GitLabProjectManager(models.Manager["GitLabProject"]):
    def path_for(self, ref: str) -> str:
        if ref.isdecimal():
            return self.filter(project_id=int(ref)).values_list("path", flat=True).first() or ""
        return canonical_project_path(ref)

    def learn(self, project_id: int, path: str) -> None:
        canonical = canonical_project_path(path)
        if not canonical:
            msg = f"{path!r} is not a project path"
            raise ValueError(msg)
        with transaction.atomic():
            self.filter(path=canonical).exclude(project_id=project_id).delete()
            self.update_or_create(project_id=project_id, defaults={"path": canonical})


class GitLabProject(models.Model):
    """A GitLab project's numeric id and canonical path; neither is a secret."""

    project_id = models.PositiveBigIntegerField(unique=True)
    path = models.CharField(max_length=255, unique=True)

    objects = GitLabProjectManager()

    def __str__(self) -> str:
        return f"{self.path} ({self.project_id})"
