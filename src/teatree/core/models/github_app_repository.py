from typing import ClassVar

from django.db import models


class GitHubAppRepository(models.Model):
    installation = models.ForeignKey(
        "core.GitHubAppInstallation", on_delete=models.CASCADE, related_name="repositories"
    )
    repo_id = models.BigIntegerField()
    confirmed = models.BooleanField(default=False)

    class Meta:
        db_table = "teatree_github_app_repository"
        verbose_name_plural = "GitHub App repositories"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["installation", "repo_id"], name="uniq_github_app_repository")
        ]

    def __str__(self) -> str:
        return f"github:{self.repo_id} ({'active' if self.confirmed else 'pending'})"
