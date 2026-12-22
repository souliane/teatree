from django.db import models


class ScannerFaultOutage(models.Model):
    """A scanner whose latest recorded failure the connect probe explained when it happened."""

    scanner = models.CharField(max_length=255, unique=True)

    def __str__(self) -> str:
        return self.scanner
