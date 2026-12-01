"""Complete authorized firm work after the request's scoped transaction commits."""

from collections.abc import Callable

from django.http import HttpResponse

from apps.core.tasks import assert_no_transaction


class PostCommitResponse(HttpResponse):
    """A response completed by tenant middleware before it reaches the caller.

    The callback owns its short tenant database scopes and performs external I/O
    between them. Ordinary request authorization and rollback remain unchanged.
    """

    def __init__(self, complete: Callable[[], HttpResponse]) -> None:
        """Keep the completion callable until the outer request transaction exits."""
        super().__init__()
        self.complete = complete

    def finish(self) -> HttpResponse:
        """Preserve inner middleware headers and cookies on the completed response."""
        assert_no_transaction()
        response = self.complete()
        for name, value in self.headers.items():
            response.headers.setdefault(name, value)
        response.cookies.update(self.cookies)
        return response
