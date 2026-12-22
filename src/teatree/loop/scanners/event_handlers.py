from teatree.core.modelkit import event_handler_declarations
from teatree.loop.scanners.event_handler_types import HandlerRegistry

HANDLERS = HandlerRegistry(declarations=event_handler_declarations.declared)
