class OwnerAskError(Exception):
    pass


class DeliveryNotReadyError(OwnerAskError):
    """The referenced merge has not reached its required delivery boundary."""
