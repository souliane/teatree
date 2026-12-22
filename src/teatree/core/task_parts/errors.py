class TaskPartError(RuntimeError):
    pass


class PartSpecError(TaskPartError, ValueError):
    pass


class PartCheckoutGoneError(TaskPartError):
    pass
