from django.http import HttpRequest

from teatree.dash.views.base import dashboard_title


def project_name(_request: HttpRequest) -> dict[str, str]:
    return {"project_name": dashboard_title()}
