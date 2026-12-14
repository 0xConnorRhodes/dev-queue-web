"""Dev session queue web: a Flask blueprint package.

The dev session queue on the web: the queue view and control
surface (reorder, park, resume, cancel, set-model, answer,
review/close, enqueue, the queue config targets, and the GLM quota
gauge) backed by a CouchDB database shared with the queue daemon.
The shared web-tools host mounts it by calling
dev_queue_web.register(host_app, url_prefix), or by registering
dev_queue_web.bp itself with that url_prefix.
"""

from .blueprint import VERSION, bp, register

__all__ = ["VERSION", "bp", "register"]
